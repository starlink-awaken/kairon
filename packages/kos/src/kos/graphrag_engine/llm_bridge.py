#!/usr/bin/env python3
"""graphrag reasoner 的 LLM 桥 — 把 rule 兜底升级为真 LLM 多跳推理.

背景 (kos-smart 探子 + INC-20261213e): GraphRAGReasoner 全部构造点都无参
(`GraphRAGReasoner()`) → llm_callable=None → reason() 永远走 _rule_based_answer
兜底, prompt 组装逻辑写了却从没被 LLM 用过. 本模块提供 make_llm_callable()
(经 kos.llm_gateway 的 aetherforge/OMLX 网关), 并由 reasoner.__init__ 默认
懒加载 — 一处接线, 所有构造点 (MCP graph_search / CLI / SDK) 全局生效.

失败语义: 网关不可达/超时 → 返回 None → 调用方 (reasoner) 回落 rule 兜底,
绝不因 LLM 故障拖死图谱查询.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from kos.llm_gateway import auth_headers, gateway_url

_TIMEOUT = 60
_MODEL = "coder"


def make_llm_callable(timeout: int = _TIMEOUT, model: str = _MODEL):
    """返回 (prompt: str) -> str | None 的 LLM 调用函数."""

    def _llm(prompt: str) -> str | None:
        url = f"{gateway_url()}/v1/chat/completions"
        payload = json.dumps(
            {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 1024,
                "temperature": 0.2,
            }
        ).encode("utf-8")
        headers = {"Content-Type": "application/json", **auth_headers()}
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
                return (data.get("choices") or [{}])[0].get("message", {}).get("content")
        except (urllib.error.URLError, TimeoutError, KeyError, ValueError, OSError):
            return None  # 调用方回落 rule 兜底

    return _llm
