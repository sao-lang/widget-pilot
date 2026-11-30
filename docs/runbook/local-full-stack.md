# 本机全栈启动 runbook（无 Docker，podman + 本机进程）

> 2026-11-27 实测口径。Docker 已卸载；`podman compose` 不可用（machine URI 故障），
> 全栈联调用**本机原生进程**跑应用服务，podman 只跑 PG/Redis 沙箱。

## 0. 前置

- PG/Redis：`podman run` 起的 `wp-m09-pg`（127.0.0.1:5432，widgetpilot/widgetpilot_dev）与
  `wp-m09-redis`（127.0.0.1:6379）。状态：`D:/apps/podman/podman.exe ps`。
- 沙箱镜像 `wp-sandbox:dev` 已存在（`podman images`）。

## 1. 对象存储 = SeaweedFS（MinIO 已归档，镜像全源拉不到）

MinIO 开源服务端 2026 起归档（dl.min.io 返回 410 Gone），daocloud/quay/1ms 均不可得。
替代：**SeaweedFS 4.55**（S3 网关，SigV4 兼容，项目 S3EvidenceStore 为 httpx+SigV4 直连，无 boto3）。

```bash
# 二进制经 gh-proxy 下载（~50MB）：
# https://gh-proxy.com/https://github.com/seaweedfs/seaweedfs/releases/download/4.55/windows_amd64.zip
/tmp/seaweedfs/weed.exe server \
  -dir E:/vsc-workspace/widgetpilot/.local/seaweedfs-data \
  -volume.max 0 -master.volumeSizeLimitMB 4096 \
  -s3 -s3.config E:/vsc-workspace/widgetpilot/.local/s3.json \
  -s3.port 9000 -ip 127.0.0.1
```

- 凭证（`infra/.local/s3.json` 已配，与 compose 默认一致）：`wpdev / wpdev-secret`，桶 `wp-dev` **PUT 自动创建**。
- 回环验证：`S3_ENDPOINT=http://127.0.0.1:9000 S3_ACCESS_KEY=wpdev S3_SECRET_KEY=wpdev-secret S3_BUCKET=wp-dev .venv/Scripts/python.exe -c "from services.sandbox_runner.ports import S3EvidenceStore; s=S3EvidenceStore(); r=s.put('smoke/t.txt', b'x'); assert s.get(f\"{r.key}#sha256:{r.hash}\")==b'x'"`

## 2. 公共环境变量（worker / control-plane 同用）

```bash
export DATABASE_URL="postgresql+asyncpg://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot"
export REDIS_URL="redis://127.0.0.1:6379/0"
export S3_ENDPOINT="http://127.0.0.1:9000" S3_ACCESS_KEY=wpdev S3_SECRET_KEY=wpdev-secret S3_BUCKET=wp-dev
export JWT_SECRET=change-me-dev-only
export WIDGETPILOT_MODEL_PROVIDERS=E:/vsc-workspace/widgetpilot/infra/deploy/model_providers.yaml
export SILICONFLOW_API_KEY=<key 经 env 注入，不落盘>
export NO_PROXY=api.siliconflow.cn          # 本机代理断流 api.siliconflow.cn
export WIDGETPILOT_CONTAINER_CLI_PATH=D:/apps/podman/podman.exe
```

## 3. 迁移 + 三服务

```bash
cd services/control_plane/migrations && DATABASE_URL="postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot" E:/vsc-workspace/widgetpilot/.venv/Scripts/python.exe -m alembic upgrade head
# control-plane（healthz 探活）
.venv/Scripts/python.exe -m uvicorn services.control_plane.api.main:app --host 127.0.0.1 --port 8000
# orchestrator worker（真实模型网关 fail-fast：缺 key 直接退出属预期）
.venv/Scripts/python.exe -m services.orchestrator.worker
# 前端
cd apps/web && pnpm dev   # :5173，/api 代理→127.0.0.1:8000
```

- 冒烟：`curl http://127.0.0.1:8000/healthz` → `{"status":"OK",...}`；注册 `POST /api/auth/register {email,password}`。

## 4. 已知事项

- intent 路由/沙箱代码在途改动时不要中途起 worker（半改状态）。
- 集成测试带 S3 环境变量后，原 MinIO 阻断的 3 例已转绿（test_m08_sandbox_pg.py 6 passed）。

## ADR-028 增量（2026-11-30 实测）

- 迁移：`0028_task_brief`（任务书档案表）。应用命令同上（alembic upgrade head），
  2026-11-30 已对 widgetpilot_test 库执行成功。
- GLiNER 本地抽取层权重：`infra/models/gliner/v1/`（onnx-community/gliner_multi
  fp32 1.17GB，经 hf-mirror.com 下载；**int8 量化版已删除**——prompt 表示塌缩
  实测不可用）。env：`WIDGETPILOT_GLINER_PATH`（默认 infra/models/gliner/v1）、
  `WIDGETPILOT_GLINER_MODEL_FILE`（默认 model.onnx）。首次加载 ~4.5s，稳态
  抽取 ~700ms（7→3 标签校准后）。
- 云端 FC 兜底：gateway 注入即启用（worker/assembly 均已接线），cheap tier；
  真实 API 探针 `.conductor/probes/cloud_fc_real_probe.py` 2/2 PASS。
- 评测门禁：`scripts/eval_parse.py --object rule`（hit@1 0.70≥0.60）、
  `scripts/eval_context.py`（PASS）、`scripts/eval_target_locate.py`（E1-E6 PASS）、
  `scripts/eval_trace.py --dsn …`（真实 E2E 后跑，树健康 PASS）。
- 场景矩阵增量：S53 取消续做 / S54 失败反馈 / S55 附件角色确认 / S56 频控显式引用 /
  S57 任务快照追踪树——真跑全 PASS（驱动脚本 task 必带 trace_id，dispatcher fail-fast）。
- SeaweedFS 启动（本会话实测可用）：
  `cd /tmp/seaweedfs && ./weed.exe server -dir <repo>/.local/seaweedfs-data -s3 -s3.config <repo>/.local/s3.json -s3.port 9000`
