"""How notice search reads a student's words when the plain title match finds too little.

public_data.search first wants every word of the query in a title (or department, or read facts). Students
write "드랍 언제까지", "국장", "휴학신청", "운해 장학금 작년": slang, words run together, and question or time
words no title carries. plan() turns such a query into groups of alternatives:

- question and time words (언제, 기간, 작년, 공지, 알려줘 …) become optional when other words remain: they only
  break ties, and "작년" is reported so the caller can point at year= / until=;
- each remaining word is a group: the word, its stem without a trailing particle (장학금은) or a glued-on
  question word (휴학신청, 드랍언제), and their synonyms (kw_mcp.knowledge.SYNONYMS plus NOTICE_SYNONYMS here);
- every alternative is matched against the title, department and board name with spaces and punctuation
  squeezed out (squeeze), so "수강정정" can find "수강신청 정정" through its synonym "수강신청정정".

Pure functions, no I/O: the same query always gives the same plan.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from kw_mcp.knowledge import SYNONYMS

# Words in notice titles, for what students call them. Values are alternatives, matched squeezed.
NOTICE_SYNONYMS: dict[str, tuple[str, ...]] = {
    # 수강
    "드랍": ("수강포기", "수강철회"), "드롭": ("수강포기", "수강철회"), "수포": ("수강포기",),
    "정정": ("수강신청정정", "수강정정"), "수강정정": ("수강신청정정", "정정"),
    "계절": ("계절학기", "계절수업"), "학포": ("학점포기",),
    # 장학·근로
    "국장": ("국가장학",), "국가장학금": ("국가장학",), "장학금": ("장학",), "장학생": ("장학",),
    "근장": ("국가근로", "근로장학"), "국근": ("국가근로",), "교근": ("교내근로",),
    "근로": ("근로장학", "국가근로", "교내근로"),
    # 학적·전공·졸업
    "복전": ("복수전공",), "부전": ("부전공",), "휴복학": ("휴학", "복학"),
    "졸작": ("졸업작품",), "졸논": ("졸업논문",),
    "등록금": ("납입",),
    # 단과대·학과 줄임말
    "컴정공": ("컴퓨터정보공학부",), "컴정": ("컴퓨터정보공학부",), "소융": ("소프트웨어학부",),
    "소웨": ("소프트웨어학부",), "정융": ("정보융합학부",), "로봇": ("로봇학부",),
    "인융대": ("인공지능융합대학",), "전정대": ("전자정보공과대학",), "인사대": ("인문사회과학대학",),
    "정법대": ("정책법학대학",), "경영대": ("경영대학",), "참빛": ("참빛인재대학",), "인제니움": ("인제니움학부대학",),
    "전자공": ("전자공학과",), "전통": ("전자통신공학과",), "전융": ("전자융합공학과",), "전기공": ("전기공학과",),
    "전재": ("전자재료공학과",), "반시공": ("반도체시스템공학부",), "건공": ("건축공학과",), "화공": ("화학공학과",),
    "스융": ("스포츠융합과학과",), "국문": ("국어국문학과",), "영산": ("영어산업학과",), "산심": ("산업심리학과",),
    "동북아": ("동북아문화산업학부",), "미컴": ("미디어커뮤니케이션학부",), "국통": ("국제통상학부",),
    "금부법": ("금융부동산법무학과",), "게콘": ("게임콘텐츠학과",), "스상재": ("스포츠상담재활학과",),
    "스전전": ("스마트전기전자학과",), "자전": ("자율전공학부",),
}

# Question and time words: no title carries them. Optional when other words remain.
QUESTION_WORDS = frozenset({
    "언제", "언제까지", "언제야", "언제임", "언제부터", "언제였지", "언제였어", "언제쯤", "기간", "기한", "날짜", "일정", "마감일", "어디", "어디서",
    "어디야", "어딨어", "어떻게", "어케", "방법", "하는법", "신청법", "뭐임", "뭐야", "뭐", "뭔가요", "몇", "며칠", "몇일", "작년", "작년엔",
    "작년에", "지난해", "올해", "올해는", "이번", "이번학기", "이번년도", "지난", "지난번", "지난학기", "공지", "공지사항", "공지글", "안내", "알려줘",
    "알려", "줘", "좀", "혹시", "관련", "있어", "있나", "있음", "있어요", "했나", "했었나", "하나요", "해요", "해", "되나", "돼", "ㅇㄷ",
    "신청",
})
LAST_YEAR_WORDS = frozenset({"작년", "작년엔", "작년에", "지난해"})
# A question word glued to the end of a word ("휴학신청", "드랍언제까지"); longest first.
_GLUED = ("언제까지", "신청서", "신청", "기간", "일정", "안내", "방법", "마감", "접수", "언제", "공지")
# Particles a word may end with ("장학금은", "기숙사에서"); longest first. 가·도·만·로 are left out: too many
# nouns end with them (강의평가, 제도, 마이크로).
_PARTICLES = ("이랑", "에서", "으로", "랑", "은", "는", "을", "를", "에", "엔")
# 이 only after three letters or more ("장학금이"; not "놀이").
_LONG_PARTICLES = ("이",)
# kw_mcp.knowledge.SYNONYMS alternatives that are too broad to stand for a word in a title on their own
# (군휴학 -> 휴학, 예비군 -> 공결, 이의신청 -> 성적): dropped here. NOTICE_SYNONYMS is written for titles.
TOO_BROAD = frozenset({"공결", "등록", "성적", "휴학", "출석", "졸업", "반환", "입영", "병무", "식단", "타대학"})
# Words naming a whole category ("학사", "장학"). Left alone, one of them matches hundreds of titles, so a
# title word asked with it (일정, 기간, 신청, 방법, 안내) is kept as a word to match: "학사 일정".
GENERIC = frozenset({"학사", "학생", "일반", "장학", "등록", "시설", "입학", "국제", "취업", "학과", "수강", "졸업"})
TITLE_WORDS = frozenset({"일정", "기간", "신청", "방법", "안내", "날짜", "마감일"})
_NOT_WORD = re.compile(r"[\W_]+")
MAX_ALTERNATIVES = 8


def squeeze(text: str) -> str:
    """Lower-cased, without spaces and punctuation: "수강신청 정정 안내" -> "수강신청정정안내"."""
    return _NOT_WORD.sub("", text).casefold()


@dataclass(frozen=True)
class Group:
    """One word of the query and what else may stand for it. alternatives[0] is the word itself."""

    word: str
    alternatives: tuple[str, ...]

    def label(self) -> str:
        """"드랍(수강포기/수강철회)", or the word alone when nothing else stands for it."""
        rest = self.alternatives[1:]
        return f"{self.word}({'/'.join(rest)})" if rest else self.word


@dataclass(frozen=True)
class Plan:
    groups: tuple[Group, ...]  # every one should match
    optional: tuple[str, ...]  # question/time words dropped from the groups; squeezed, they only break ties
    dropped: tuple[str, ...]  # the dropped words as written
    last_year: bool  # "작년" or the like was asked

    def used(self) -> list[str]:
        return [g.label() for g in self.groups]

    def topic(self) -> str:
        """One word to look the question up elsewhere (academic_calendar): the first word's first synonym
        ("드랍" -> "수강포기"), else the word."""
        if not self.groups:
            return ""
        first = self.groups[0]
        return first.alternatives[1] if len(first.alternatives) > 1 else first.word


def _synonyms(word: str) -> list[str]:
    out = list(NOTICE_SYNONYMS.get(word, ()))
    out += [alt for alt in SYNONYMS.get(word, "").split() if squeeze(alt) not in TOO_BROAD]
    return out


def _known(word: str) -> bool:
    return word in NOTICE_SYNONYMS or word in SYNONYMS


def _stems(word: str) -> list[str]:
    """The word without a glued-on question word or a trailing particle, when at least two letters remain
    (three before 이). A word the synonym tables know is taken as it is ("마이크로" is not "마이크" + 로)."""
    if _known(word):
        return []
    out = [word[: -len(tail)] for tail in (*_GLUED, *_PARTICLES) if word.endswith(tail) and len(word) - len(tail) >= 2]
    out += [word[: -len(tail)] for tail in _LONG_PARTICLES if word.endswith(tail) and len(word) - len(tail) >= 3]
    return out


def _group(word: str, others: frozenset[str] = frozenset()) -> Group:
    """others: the query's other words. An alternative equal to one of them is left out, so one word of a title
    never counts for two words of the query ("성적 이의신청": 이의신청's synonym 성적 is a word of its own)."""
    stems = [word, *_stems(word)]
    stems += [s for stem in stems[1:] for s in _stems(stem)]  # "휴학신청은" -> "휴학신청" -> "휴학"
    found = [alt for stem in stems for alt in (stem, *_synonyms(stem))]
    own = squeeze(word)
    alternatives: list[str] = []
    for alt in found:
        flat = squeeze(alt)
        if not flat or flat in alternatives:
            continue
        if flat == own or (len(flat) >= 2 and flat not in QUESTION_WORDS and flat not in others):
            alternatives.append(flat)
    return Group(word, tuple(alternatives[:MAX_ALTERNATIVES]))


def plan(query: str) -> Plan:
    """The groups a relaxed search matches for query. Question words are dropped only when other words remain."""
    words = list(dict.fromkeys(w for w in (squeeze(t) for t in query.split()) if w))  # "휴·복학" -> "휴복학"
    asked = [w for w in words if w not in QUESTION_WORDS]
    if asked and all(w in GENERIC for w in asked):  # "학사 일정": 일정 is what is asked about
        asked = [w for w in words if w not in QUESTION_WORDS or w in TITLE_WORDS]
    dropped = tuple(w for w in words if w not in asked) if asked else ()
    kept = asked or words
    groups = tuple(_group(w, frozenset(kept) - {w}) for w in kept)
    return Plan(groups=groups, optional=tuple(squeeze(w) for w in dropped), dropped=dropped,
                last_year=any(w in LAST_YEAR_WORDS for w in words))
