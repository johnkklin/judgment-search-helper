# -*- coding: utf-8 -*-
"""
從一段文字中找出裁判字號，例如：

  最高法院110年度台上字第1號民事判決
  臺灣高等法院臺南分院 111 年度上訴字第 123 號
  110年臺上字第01號
  一一〇年度台上字第一二三號
  最高法院110年度台上字第1、2號
  111年憲判字第1號

回傳每個字號的 法院代碼（有寫才有）、年度、字別、號次、民刑事別、判決/裁定。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, asdict

from fjud import COURTS

# ---------- 中文數字 ----------
_CN_DIGIT = {"〇": 0, "○": 0, "零": 0, "一": 1, "二": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}
_NUM = r"[0-9]+|[〇○零一二三四五六七八九十百千]+"


def to_int(s: str) -> int | None:
    s = s.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if not any(c in _CN_UNIT for c in s):          # 一一〇 → 110（逐字）
        try:
            return int("".join(str(_CN_DIGIT[c]) for c in s))
        except KeyError:
            return None
    total, cur = 0, 0                               # 一百一十 → 110（位值）
    for c in s:
        if c in _CN_DIGIT:
            cur = _CN_DIGIT[c]
        elif c in _CN_UNIT:
            total += (cur or 1) * _CN_UNIT[c]
            cur = 0
        else:
            return None
    return total + cur


# ---------- 法院名稱 → 代碼 ----------
def _norm_court(s: str) -> str:
    return re.sub(r"\s+", "", s.replace("台", "臺"))


def _court_aliases():
    alias = {}
    for code, name in COURTS:
        if not code or code == "001":
            continue
        n = _norm_court(re.sub(r"[（(].*?[)）]", "", name))
        if "－" in n:                    # 「司法院－訴願決定」之類，不會出現在字號前
            continue
        names = {n}
        for pre in ("臺灣", "福建"):
            if n.startswith(pre):
                names.add(n[len(pre):])
        for x in list(names):
            if x.endswith("地方法院"):
                names.add(x[:-4] + "地院")          # 臺北地院
            m = re.match(r"(?:臺灣)?高等法院(..)分院$", x)
            if m:
                names.add(m.group(1) + "高分院")    # 臺中高分院
                names.add("臺灣高等法院" + m.group(1) + "分院")
        # 「臺北高等行政法院 高等庭」→ 一般只寫「臺北高等行政法院」
        if n.endswith("高等庭"):
            names.add(n[:-3])
        for x in names:
            alias.setdefault(x, code)
    alias.update({
        "高等法院": "TPH", "臺灣高等法院": "TPH", "臺高院": "TPH",
        "智慧財產法院": "IPC", "智財法院": "IPC", "智慧財產及商業法院": "IPC",
        "臺灣板橋地方法院": "PCD", "板橋地方法院": "PCD", "板橋地院": "PCD",
        "公務員懲戒委員會": "TPP", "懲戒法院": "TPP",
        "高雄少年及家事法院": "KSY", "臺灣高雄少年法院": "KSY",
        "行政法院": "TPA", "司法院大法官": "JCC",
    })
    return alias


COURT_ALIASES = _court_aliases()
_COURT_RE = re.compile(
    "(" + "|".join(re.escape(a) for a in sorted(COURT_ALIASES, key=len, reverse=True)) + r")\s*$")
COURT_NAME = {c: n for c, n in COURTS}

# ---------- 字號 ----------
_CITE_RE = re.compile(
    rf"(?<![0-9〇○零一二三四五六七八九十百千])(?P<year>{_NUM})\s*年\s*度?\s*"
    r"(?P<word>[一-鿿]{1,8}?)\s*字\s*第\s*"
    rf"(?P<nos>(?:{_NUM})(?:\s*[、,，及與和至~\-－—]\s*(?:{_NUM}))*)\s*號"
    r"(?P<tail>\s*(?:民事|刑事|行政|家事|懲戒)?\s*(?:判決|裁定|判例|決議|判字|裁判|決定)?)")

_KIND_RE = re.compile(r"(民事|刑事|行政|家事|懲戒)")
_TYPE_RE = re.compile(r"(判決|裁定|判例|決議|決定)")


@dataclass
class Citation:
    raw: str            # 原文
    court: str          # 法院代碼，沒寫則空白
    court_name: str
    year: str
    word: str           # 已轉成網站用字（臺→台）
    no: str
    no_end: str = ""
    kind: str = ""      # 民事／刑事…
    type: str = ""      # 判決／裁定…
    skip: str = ""      # 不需查詢的原因（例如檢察署案號）

    @property
    def label(self) -> str:
        court = f"{self.court_name} " if self.court_name else ""
        nian = "年" if self.word.startswith("憲") else "年度"    # 憲法法庭寫「111年憲判字」
        s = f"{court}{self.year}{nian}{self.word}字第{self.no}"
        if self.no_end:
            s += f"至{self.no_end}"
        return s + "號" + self.kind + self.type

    def to_dict(self):
        d = asdict(self)
        d["label"] = self.label
        return d


# 檢察署的案號（偵查、執行、相驗…）不是法院裁判，查了也查不到
_PROSECUTOR_WORDS = {"他", "相", "執", "核退", "核交", "蒞", "執聲", "執字"}


def _skip_reason(word: str) -> str:
    if "偵" in word or word in _PROSECUTOR_WORDS:
        return "檢察署案號，不是法院裁判"
    return ""


def find_citations(text: str, limit: int = 100) -> list[Citation]:
    """找出文字中所有裁判字號（依出現順序、去除重複）。"""
    if not text:
        return []
    t = unicodedata.normalize("NFKC", text)        # 全形數字、全形空白 → 半形
    t = t.replace("　", " ")
    out, seen = [], set()
    for m in _CITE_RE.finditer(t):
        year = to_int(m.group("year"))
        if year is None or not (1 <= year <= 200):
            continue
        word = re.sub(r"\s+", "", m.group("word")).replace("臺", "台")
        # 字別前面若誤吃到「年度」等字就跳過
        if not word or word in ("度",):
            continue
        before = t[max(0, m.start() - 30):m.start()]
        cm = _COURT_RE.search(_norm_court(before))
        court = COURT_ALIASES.get(cm.group(1), "") if cm else ""
        tail = m.group("tail") or ""
        km, tm = _KIND_RE.search(tail), _TYPE_RE.search(tail)
        kind = km.group(1) if km else ""
        typ = tm.group(1) if tm else ""

        # 號次：「1、2號」→ 兩筆；「1至5號」→ 一個區間
        parts = re.split(r"\s*([、,，及與和]|[至~\-－—])\s*", m.group("nos"))
        nums = []   # [(no, no_end)]
        i = 0
        while i < len(parts):
            n = to_int(parts[i])
            sep = parts[i + 1] if i + 1 < len(parts) else ""
            if sep and sep in "至~-－—" and i + 2 < len(parts):
                nums.append((n, to_int(parts[i + 2])))
                i += 4
            else:
                nums.append((n, None))
                i += 2
        raw = (cm.group(1) if cm else "") + m.group(0).strip()
        for n, ne in nums:
            if n is None:
                continue
            c = Citation(raw=raw, court=court, court_name=COURT_NAME.get(court, "") if court else "",
                         year=str(year), word=word, no=str(n),
                         no_end=str(ne) if ne else "", kind=kind, type=typ,
                         skip=_skip_reason(word))
            key = (c.court, c.year, c.word, c.no, c.no_end)
            if key not in seen:
                seen.add(key)
                out.append(c)
            if len(out) >= limit:
                return _merge(out)
    return _merge(out)


def _merge(cites: list[Citation]) -> list[Citation]:
    """同一字號若有一處寫了法院、另一處沒寫，只保留有法院的那筆。"""
    with_court = {(c.year, c.word, c.no, c.no_end) for c in cites if c.court}
    return [c for c in cites if c.court or (c.year, c.word, c.no, c.no_end) not in with_court]


if __name__ == "__main__":
    import sys
    s = " ".join(sys.argv[1:]) or sys.stdin.read()
    for c in find_citations(s):
        print(c.label, "|", c.court or "(未指定法院)", c.year, c.word, c.no, c.no_end, c.kind, c.type)
