"""启动触发必须问到不到期（reports/200 §6）。

2026-12-02 10:00:57 服务为上线"日志链路守护"重启一次，10:01:54 立刻又起了一轮
更新：**13.9 分钟**（10:01:54→10:15:50）、`价格更新完成: 成功 2, 失败 0` ——
增量检查只发现 2 只过期，其余时间全花在外围全流程上（5,582 只股票全集、上市
元数据、CSRC 行业、公告、ETF、指数估值、指标重算）。

旧实现只要 `enabled and not paused` 就**无条件** `run_auto_update_child()`，
从不问 `auto_update_is_due()`。本文件只钉"门禁这一层"的决策：不触发真实启动
维护（那条路径会扫全库、起调度器线程，属别处用例的职责）。
"""

from __future__ import annotations

import pytest

from app.web import main as web_main


class _FakeController:
    def __init__(self, *, enabled: bool = True, paused: bool = False) -> None:
        self._status = {"enabled": enabled, "paused": paused}

    def status(self) -> dict:
        return dict(self._status)


@pytest.mark.parametrize(
    ("enabled", "paused", "due_reason", "expected"),
    [
        # 开启且到期 → 跑
        (True, False, "raw", True),
        # 开启且只差源侧 qfq → 不跑整轮（等源侧，交给调度器退避重试）
        (True, False, "qfq", False),
        # 开启且完全到期（有重试任务）→ 跑
        (True, False, "retry", True),
        # 开启但今天已经更新完 → 不跑
        (True, False, "", False),
        # 关闭 / 暂停 → 不跑（且不该去问到不到期）
        (False, False, "raw", False),
        (True, True, "raw", False),
    ],
)
def test_startup_update_decision(
    monkeypatch, enabled: bool, paused: bool, due_reason: str, expected: bool,
) -> None:
    monkeypatch.setattr(
        web_main,
        "auto_update_due_reason",
        lambda *_a, **_k: due_reason,
    )
    decision = web_main._should_run_startup_update(None, None, _FakeController(enabled=enabled, paused=paused))
    assert decision is expected


def test_startup_update_decision_survives_gate_failure(monkeypatch) -> None:
    """门禁自身抛异常 → 回落到旧行为（跑），绝不因为判据出错就不更新。"""

    def _boom(*_a, **_k):
        raise RuntimeError("判据炸了")

    monkeypatch.setattr(web_main, "auto_update_due_reason", _boom)
    assert web_main._should_run_startup_update(None, None, _FakeController()) is True
