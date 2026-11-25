"""M20 Provider 接入层（设计 §2.4 monorepo 落位）。

ProviderAdapter Protocol / Pydantic 配置 schema / OpenAI-compatible adapter /
fallback 分档网关 / embedding-rerank-NER 端口实现 / health 探测。
Responses wire adapter 为 v1.4 设计占位未实现（config 校验即 fail-fast，
见 docs/modules/M20-模型依赖与测试缺口标注.md）。
"""
