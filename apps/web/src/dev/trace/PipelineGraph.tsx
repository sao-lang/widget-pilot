/**
 * M18 §链路追踪：管线图（SVG）。
 *
 * 14 节点横向排布、两行折返；节点按 status 着色
 * （OK 绿 / REPAIRED 橙 / DENIED 红 / FAILED 红 / SKIPPED 灰 / DEGRADED 黄）；
 * 点击节点回调 onSelect(step_no)。纯展示组件。
 */
import { statusColor, type PipelineNode } from "./types.ts";

interface Props {
  pipeline: PipelineNode[];
  selected: string | null;
  onSelect: (step: string) => void;
  className?: string;
}

const NODE_W = 120;
const NODE_H = 44;
const GAP_X = 24;
const GAP_Y = 64;
const PER_ROW = 7;

export default function PipelineGraph({ pipeline, selected, onSelect, className }: Props) {
  const rows = Math.max(1, Math.ceil(pipeline.length / PER_ROW));
  const width = PER_ROW * (NODE_W + GAP_X) - GAP_X + 16;
  const height = rows * NODE_H + (rows - 1) * GAP_Y + 16;

  return (
    <figure className={className} aria-label="管线图">
      <svg
        viewBox={`0 0 ${width} ${height}`}
        width="100%"
        role="img"
        style={{ maxWidth: width }}
      >
        {pipeline.map((node, i) => {
          const row = Math.floor(i / PER_ROW);
          const col = i % PER_ROW;
          // 第二行折返：蛇形排布（右→左），相邻行节点垂直相邻
          const x = (row % 2 === 0 ? col : PER_ROW - 1 - col) * (NODE_W + GAP_X) + 8;
          const y = row * (NODE_H + GAP_Y) + 8;
          const color = statusColor(node.status);
          const isSel = selected === node.step_no;
          return (
            <g
              key={node.step_no}
              transform={`translate(${x}, ${y})`}
              role="button"
              tabIndex={0}
              aria-label={`${node.step_no} ${node.name} ${node.status}`}
              style={{ cursor: "pointer" }}
              onClick={() => onSelect(node.step_no)}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") onSelect(node.step_no);
              }}
            >
              <rect
                width={NODE_W}
                height={NODE_H}
                rx={8}
                fill={color}
                fillOpacity={0.18}
                stroke={color}
                strokeWidth={isSel ? 3 : 1.5}
              />
              <text x={8} y={18} fontSize={11} fill="#333">{node.step_no}</text>
              <text x={8} y={34} fontSize={12} fill="#111">{node.name}</text>
            </g>
          );
        })}
      </svg>
    </figure>
  );
}
