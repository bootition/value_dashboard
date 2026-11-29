"""事故出处：2026-11-19 —— 腾讯股本回填把 10 只科创板股票判成 `name_mismatch`。

行为契约（本文件守的那一条）：交易所清单给的**干净简称**（「星环科技」）与腾讯
行情给的**带监管后缀简称**（「星环科技-U」「优刻得-W」）必须判为同一只股票。
`-U` = 科创板未盈利标记，`-W` = 同股不同权标记，交易所清单从不带这两个后缀。
判据的唯一实现在 `app/core/share_name.py`；`app/core/adapters/akshare_adapter.py`
与 `scripts/rebuild_share_capital.py` 都只是调用方（AGENTS R1 一个事实一个实现）。

事故：两份实现分叉 —— 适配器只剥 ST/XD/XR/DR/N/C 前缀且用**严格相等**比较，
重建脚本同样只剥前缀但用**子串容忍**。于是 688031 星环科技、688062 迈威生物、
688158 优刻得、688213 思特威、688165/688176/688180/688192/688197/688220 在
「增量回填」里被全部拒收，在「重建脚本」里却可能通过 —— 同一只股票两个结论。

反向用例纪律（AGENTS R2）：`test_short_or_blank_names_never_match` 与
`test_short_names_must_not_match` 断言清理后为空/过短的名字一律不匹配。
若有人让「两边都空算相等」、或去掉子串容忍的长度下限，本文件会变红。

只 import 纯函数：不连库、不发网络请求（AGENTS W6 靶向测试约束）。
"""

from __future__ import annotations

import pytest

from app.core.share_name import clean_share_name, share_names_match

# (local=交易所清单简称, remote=腾讯行情简称, 期望是否同一只股票)
MATCH_CASES = [
    ("星环科技", "星环科技-U", True),      # 688031 未盈利标记
    ("优刻得", "优刻得-W", True),          # 688158 同股不同权标记
    ("思特威", "思特威-W", True),          # 688213
    ("首药控股", "首药控股-U", True),      # 688197
    ("贵州茅台", "五粮液", False),         # 两只不同的股票
    ("中国石油", "中国石化", False),       # 同名不同业，不得被子串容忍放过
    ("", "星环科技", False),               # 任一侧为空 → 不匹配
    ("星环科技", "", False),
    ("ST舍得", "舍得酒业", True),          # ST 前缀剥离
    ("XD中国石油", "中国石油", True),      # 除息前缀剥离
    ("中国石油", "XD中国石油", True),      # 判据与方向无关
    # 反向用例：清理后过短的名字不得靠子串容忍配上对
    ("ST股", "ST", False),
    ("A", "AB", False),
    # 保留重建脚本既有的历史容忍度（较长名包含较短名，双方 ≥2 字）
    ("舍得", "舍得酒业", True),
    ("中国石油", "中国石油化工", True),
]


@pytest.mark.parametrize(("local", "remote", "expected"), MATCH_CASES)
def test_share_names_match_table(local: str, remote: str, expected: bool) -> None:
    assert share_names_match(local, remote) is expected
    # 判据必须对称：调用方谁在左谁在右不应改变结论
    assert share_names_match(remote, local) is expected


@pytest.mark.parametrize(
    "raw",
    [
        "星环科技-U",
        "星环科技-W",
        "星环科技-UW",
        "星环科技-WV",
        "星环科技-WD",
        "星环科技-UWD",
        "星环科技-uwd",   # 后缀大小写不敏感
    ],
)
def test_suffix_marks_are_stripped(raw: str) -> None:
    assert clean_share_name(raw) == "星环科技"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("XD星环科技-U", "星环科技"),          # 前缀与后缀叠加，循环剥干净
        ("*ST舍得酒业", "舍得酒业"),
        (" 星环科技 - U ", "星环科技"),        # 空白不影响
        ("万科A", "万科A"),                    # 不得误剥以 A 结尾的正常简称
        ("中国石油", "中国石油"),
        ("中国-U石油", "中国-U石油"),          # 后缀只认末尾
    ],
)
def test_clean_share_name_normalizes(raw: str, expected: str) -> None:
    assert clean_share_name(raw) == expected


def test_short_or_blank_names_never_match() -> None:
    assert share_names_match("", "") is False
    # 清理后为空（含只剩空白 / 只剩后缀标记）同样不得视为匹配
    assert share_names_match(" ", "-U") is False
    assert share_names_match("ST", "XD") is False


def test_short_names_must_not_match() -> None:
    # 单字名不得被子串容忍放过（"A" 是 "AB" 的子串，但不是同一只股票）
    assert share_names_match("A", "AB") is False
    assert share_names_match("万", "万科A") is False
