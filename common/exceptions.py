# -*- coding: utf-8 -*-
"""项目统一异常分类体系。

判断标准：这个错误 10 秒后原样重试一次，有没有可能成功？
- 有可能（网络超时、连接中断、限流）→ RetryableError
- 不可能（鉴权失败、配置错误、schema 不匹配）→ NonRetryableError
"""


class GovernanceError(Exception):
    """项目统一异常基类。"""


class RetryableError(GovernanceError):
    """瞬时性错误，值得重试：网络超时、连接中断、限流等。"""


class NonRetryableError(GovernanceError):
    """确定性错误，重试无意义：鉴权失败、配置错误、schema 不匹配、参数非法。"""


# ============================================================
# Milvus 异常
# ============================================================


class MilvusConnectionError(RetryableError):
    """Milvus 连接/网络类错误（超时、断连、服务不可用）。"""


class MilvusAuthError(NonRetryableError):
    """Milvus 鉴权失败（如 MILVUS_TOKEN 错误）。"""


class MilvusSchemaError(NonRetryableError):
    """Milvus schema 不匹配（集合/字段/维度不符）。"""


# ============================================================
# LLM 异常
# ============================================================


class LLMAuthError(NonRetryableError):
    """LLM API Key 无效或过期。"""


class LLMRateLimitError(RetryableError):
    """LLM 触发限流（429）。"""


class LLMTimeoutError(RetryableError):
    """LLM 网络超时/连接错误。"""


class LLMResponseFormatError(RetryableError):
    """LLM 返回格式异常（结构化输出解析失败/function call 未触发）。

    归为可重试：格式抖动是模型瞬态行为，快速重试通常可恢复，
    与 llm_client 既有"格式错误 1s 快速重试"逻辑一致。
    """


class LLMUnknownError(RetryableError):
    """未分类的 LLM 错误（既非鉴权，也非已知的网络/限流类）。

    可能是瞬时故障，也可能是代码或网关的确定性缺陷，故只做有限次重试，
    避免"未知错误 × 5 次"的无效等待。
    """


# ============================================================
# LLM 批次熔断
# ============================================================


class LLMBatchAbortError(GovernanceError):
    """批次熔断：模型调用连续失败达到阈值，本轮终止。

    与普通异常的区别：**不允许被节点当作单行失败吞掉**，否则"系统没算完"
    会被伪装成"数据不合格"。

    触发原因不限于模型服务不可用：批次函数自身的持续报错同样会让连续失败
    计数达到阈值，判定依据是熔断阈值而非异常类型，完整堆栈见当次模块日志。

    run（`common.llm_batch.BatchRun`）：熔断时已跑成功批次的结果；没有则为
    None。该字段是**可选能力**——需要"把已完成部分落盘"的上层自行消费，
    目前只有 quality_check 消费（降级写盘 + 退出码 2）；其余模块（落标两个、
    标准维护）不消费：落标靠分片增量写盘保留已完成部分，标准维护没有可用的
    部分产物，异常上抛到 `main.py` 后由入口打印原因/日志/文件状态并以
    退出码 2 结束。异常必须上抛，不能把没跑完当成通过。
    """

    def __init__(self, message: str, run=None):
        super().__init__(message)
        self.run = run
