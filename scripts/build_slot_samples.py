"""生成 infra/models/slot-tagger/v1/samples.json(ADR-022 kNN 槽位迁移样本库)。

从 docs/samples/widget-description-corpus.json(66 条)转换:
- 排除 out_of_scope(拒绝类恒出自 L1,I14 纪律)与 clarify_answer(澄清回答
  不适合槽位迁移)→ 57 条可迁移样本;
- slots 值全部取自样本 text 的真实中文 token(grid/host/data),保证
  compile_spec 可直接消费;grid 组合值取首段(如 4x4+2x1 → 4x4)。

用法:.venv/Scripts/python.exe scripts/build_slot_samples.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "docs/samples/widget-description-corpus.json"
OUT = ROOT / "infra/models/slot-tagger/v1/samples.json"

_INTENT_MAP = {
    "create": "WIDGET_GENERATION",
    "modify": "WIDGET_MODIFY",
    "delete": "WIDGET_CANCEL",
}
_HOST_MAP = {
    "desktop": "桌面",
    "lock": "锁屏",
    "home": "主屏",
    "neg1": "负一屏",
}
# 与 rule.py._LOCAL_DATA 同族的数据词(此处静态提取,运行期零依赖)
_DATA_RE = re.compile(
    r"日期|星期|时间|天气|步数|心率|电量|清单|待办|备忘|倒计时|新闻|股票|快递|日历|任务|日程|农历|秒表|番茄钟"
)

_VALID_GRIDS = {
    "1x2", "2x1", "2x2", "2x3", "2x4", "3x2", "4x2", "4x3", "4x4", "5x3",
}


def main() -> int:
    corpus = json.loads(CORPUS.read_text(encoding="utf-8"))
    out_samples: list[dict] = []
    skipped: list[str] = []
    for s in corpus["samples"]:
        c = s["components"]
        intent = _INTENT_MAP.get(c["intent"])
        if intent is None:
            skipped.append(f"{s['id']}:{c['intent']}")
            continue
        slots: dict[str, str] = {}
        grid_raw = str(c.get("grid", "none"))
        grid = grid_raw.split("+")[0]
        if grid in _VALID_GRIDS:
            slots["grid"] = grid
        host = _HOST_MAP.get(c.get("host", "none"), "")
        if host:
            slots["host"] = host
        m = _DATA_RE.search(s["text"])
        if m:
            slots["data"] = m.group(0)
        out_samples.append({
            "id": s["id"],
            "text": s["text"],
            "intent": intent,
            "slots": slots,
        })
    payload = {
        "version": "v1.1",
        "source": "docs/samples/widget-description-corpus.json v1.1",
        "embedding_model": "paraphrase-multilingual-MiniLM-L12-v2 (quantized ONNX)",
        "samples": out_samples,
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"written {len(out_samples)} samples -> {OUT}")
    print("skipped:", ", ".join(skipped))
    no_grid = [s["id"] for s in out_samples if "grid" not in s["slots"]]
    print(f"no-grid samples ({len(no_grid)}):", ", ".join(no_grid))
    return 0


if __name__ == "__main__":
    sys.exit(main())
