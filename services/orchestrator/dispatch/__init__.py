"""dispatcher 五件套（§4.2-A）：QueueClient / GateKeeper / ChannelRouter /
FanoutPlanner+Aggregator / WriteBack。

dispatcher.py 退化为组合根 + process_one 五步编排（ACK 收口唯一出口）。
"""

from services.orchestrator.dispatch.channel_router import (
    ChannelRouter,
    DeterministicRunnerFn,
    OccurrenceSink,
)
from services.orchestrator.dispatch.fact_reader import (
    read_fact_summary,
    read_fact_summary_with_index,
)
from services.orchestrator.dispatch.fanout_planner import Aggregator, FanoutPlanner
from services.orchestrator.dispatch.fields import (
    REJECT_CODES,
    TASK_QUEUE_KEY,
    Task,
    TaskValue,
    ValidatorFn,
    decode_message,
    needs_clarification_answer,
    normalize_reason,
    task_attachments,
    task_str,
)
from services.orchestrator.dispatch.gate_keeper import GateKeeper
from services.orchestrator.dispatch.queue_client import RedisTaskQueue
from services.orchestrator.dispatch.write_back import WriteBack

__all__ = [
    "REJECT_CODES",
    "TASK_QUEUE_KEY",
    "Aggregator",
    "ChannelRouter",
    "DeterministicRunnerFn",
    "FanoutPlanner",
    "GateKeeper",
    "OccurrenceSink",
    "RedisTaskQueue",
    "Task",
    "TaskValue",
    "ValidatorFn",
    "WriteBack",
    "decode_message",
    "needs_clarification_answer",
    "normalize_reason",
    "read_fact_summary",
    "read_fact_summary_with_index",
    "task_attachments",
    "task_str",
]
