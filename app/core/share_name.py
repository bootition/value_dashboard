"""股票简称归一化与匹配 —— 腾讯股本回填的**唯一**口径（AGENTS R1）。

事故（2026-11-19 取证）：腾讯实时行情接口给的简称带**监管后缀** —— 科创板
未盈利标记 `-U`、同股不同权标记 `-W`（如「星环科技-U」「优刻得-W」），而
交易所清单给的是**干净简称**（「星环科技」「优刻得」）。

两份实现曾经分叉（同一只股票，两条路径两个结论）：
  * `app/core/adapters/akshare_adapter.py` —— 只剥 ST/XD/XR/DR/N/C **前缀**，
    比较用**严格相等** `!=` → 判 `name_mismatch` 拒收；
  * `scripts/rebuild_share_capital.py` —— 同样只剥前缀，但比较用**子串容忍**
    （`remote not in local and local not in remote`）→ 可能放行。
结果：10 只科创板股票（688031 星环科技、688062 迈威生物、688158 优刻得、
688213 思特威、688165/688176/688180/688192/688197/688220）在「增量回填」
里被全部拒绝，`total_shares` / `circ_shares` 长期为空。

因此：**前缀/后缀剥离规则与「是否算同一只股票」只允许在本模块实现**。
两个调用方只保留薄包装（`_clean_share_name` / `_clean_name`）与对
`share_names_match()` 的直接调用，禁止再各自写一份正则。
"""

from __future__ import annotations

import re

# 前缀：ST（含 *ST）/ 除权除息（XD/XR/DR）/ 新股（N）/ 次新（C）标记，可叠加。
_PREFIX_RE = re.compile(r"^(?:\*?ST|XD|XR|DR|N|C)+", re.IGNORECASE)
# 后缀：科创板/创业板监管标记（U=未盈利、W=同股不同权、V=VIE/协议控制、D=其他），
# 组合形态（-UW / -WV / -WD / -UWD）必须一次剥干净，故长选项排在前面。
_SUFFIX_RE = re.compile(r"-(?:UWD|UW|WV|WD|U|W|V|D)$", re.IGNORECASE)
# 子串容忍的最短长度：A股简称最短 2 字（「舍得」「万科A」），
# 再短的（"A"）一律不认，防止过短名把两只不同的股票配成一对。
_MIN_SUBSTRING_CHARS = 2


def clean_share_name(name: str) -> str:
    """去空白 → 转大写 → 循环剥前缀与后缀，返回用于比较的干净简称。"""
    cleaned = "".join((name or "").split()).upper()
    previous = None
    while previous != cleaned:
        previous = cleaned
        cleaned = _PREFIX_RE.sub("", cleaned)
        cleaned = _SUFFIX_RE.sub("", cleaned)
    return cleaned


def share_names_match(local: str, remote: str) -> bool:
    """交易所清单简称（local）与行情简称（remote）是否指向同一只股票。

    判据按以下顺序，不得放宽：
      1. 清理后**任一侧为空 → False**（"两边都空"也算不匹配，不许放水）；
      2. 清理后完全相等 → True（`-U` / `-W` / `-UW` / `-UWD` 在清理时已剥掉）；
      3. 否则只允许「一方是另一方的子串」，且双方清理后都 ≥2 个字符
         —— 保留重建脚本既有的历史容忍度（「舍得」vs「舍得酒业」），
         同时挡住 "A" 这类过短名误配。
    """
    cleaned_local = clean_share_name(local)
    cleaned_remote = clean_share_name(remote)
    if not cleaned_local or not cleaned_remote:
        return False
    if cleaned_local == cleaned_remote:
        return True
    if min(len(cleaned_local), len(cleaned_remote)) < _MIN_SUBSTRING_CHARS:
        return False
    return cleaned_local in cleaned_remote or cleaned_remote in cleaned_local
