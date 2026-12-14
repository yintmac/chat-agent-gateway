"""Recognize explicit work requests addressed to the Mattermost recipient."""

import re
from enum import Enum, auto
from unicodedata import normalize


MAX_BODY_CHARS = 4096


class Intent(Enum):
    WORK = auto()
    OTHER = auto()
    UNCLEAR = auto()


_GREETING = re.compile(
    r"^(?:早上好|晚上好|中午好|你好|您好|早安|嗨|good morning|good evening|hello|hi|hey)"
    r"(?:[,。!\s]+|$)",
    re.IGNORECASE,
)
_CLAUSE_MARK = re.compile(
    r"^[ \t]*>[^\n]*|```[\s\S]*?(?:```|\Z)"
    r'|"[^"\n]*(?:"|$)|“[^”\n]*(?:”|$)|「[^」\n]*(?:」|$)|『[^』\n]*(?:』|$)'
    r"|‘[^’\n]*(?:’|$)|(?<!\w)'[^'\n]*(?:'|$)|`[^`\n]*(?:`|$)"
    r"|(?P<boundary>[,。!?;\n]+|\.(?=\s|$))",
    re.MULTILINE,
)
_QUOTED_SENTENCE_END = re.compile(r"""[.!?。]["'”’」』]$""")
_SPACE = re.compile(r"[^\S\n]+")
_MENTION = r"@[a-z0-9_.-]+"
_MENTIONS = rf"{_MENTION}(?:[ \t]+{_MENTION})*"
_ADDRESS = re.compile(
    rf"^(?:(?:请|麻烦|please\b)\s*)?(?P<names>{_MENTIONS})[\s:]*",
    re.IGNORECASE | re.ASCII,
)
_TASK_LIST = re.compile(r"[^>\n]{0,32}(?:任务拆分|任务分工|任务分配|工作分工)\s*:?")
_ASSIGNMENT_ITEM = re.compile(
    rf"^(?:[-+*]|\d+[.)、])\s+(?P<work>.+?)(?<=[\s。:])(?P<names>{_MENTIONS})$",
    re.IGNORECASE | re.ASCII,
)
_DELIVERABLE = re.compile(
    r"(?:请|麻烦|需要|可以)\s*(?:先|再)?\s*(?:出|提交|给出|整理|补)(?:出)?"
    r"[^,。!?;\n]{0,16}(?:方案|报告|文档|清单|计划|结论)"
)
_EXPLICIT_ASSIGNMENT = re.compile(
    rf"(?:由|请|麻烦|你们?(?:和|跟))\s*(?P<name>{_MENTION})(?:\s*老师)?\s*"
    r"(?:一起)?(?:负责|核对|处理|跟进|确认|复核)",
    re.IGNORECASE | re.ASCII,
)
_TEXT_ONLY = re.compile(
    r"^[ \t]*(?:>|```|[\"'“‘「『])"
    r"|仅供参考|给你做背景|知道就好|只同步|原话|转述|转发(?:内容|一下|自|的|[ :])"
    r"|^转发[^,。!?\n:]+(?::|(?:的消息|的留言|的邮件)[ \t]*$)"
    r"|(?:说|写道|问)(?:过)?\s*(?:[:,\"'“‘「『]|$)"
    r"|\b(?:fyi|just sharing|for (?:your information|context|reference)|no action needed)\b"
    r"|\b(?:said|wrote|asked|told)(?:\s*[:,\"'“‘]|\s*$|\s+that\b)"
    r"|\b(?:says|writes)\s*(?:[:,]|$)"
    r"|\b(?:asked|told) (?:me|him|her|them)\b|\b(?:asked|told) [\w'-]+\s*[:,]"
    r"|\b(?:forwarded|quoted) from\b",
    re.IGNORECASE | re.MULTILINE,
)
_OPEN_RELAY = re.compile(r"转发|转述|原话|\b(?:forwarded|quoted) from\b", re.IGNORECASE)
_QUOTE_END = ('"', "'", "”", "’", "」", "』")
_WITHDRAWN = re.compile(
    r"^(?:(?:等等|其实)\s*)?(?:(?:请|麻烦)\s*)?(?:你|您)?\s*"
    r"(?:(?:现在|暂时|先)\s*)?"
    r"(?:不用|不必|无需|不要|别(?:再|去|查|看|管|处理|跟进|接手|核对|修))"
    r"|^(?:please\s+)?(?:you\s+)?"
    r"(?:don['’]t|do not|no need|no action needed)\b",
    re.IGNORECASE,
)
_ZH_REQUEST = (
    r"(?:(?:(?:我想|想)?(?:请|麻烦)\s*(?:你|您|老师)?"
    r"|(?:你|您)?\s*(?:能不能|能否|可不可以|可以|方便)\s*(?:请(?:你|您)?)?"
    r"|(?:你|您)\s*能)\s*(?:帮我|帮忙)?|帮我|帮忙)\s*(?:先|再|亲自)?\s*"
)
_EN_REQUEST = (
    r"(?:please\s+|(?:can|could|will|would)\s+you(?:\s+please)?\s+"
    r"|(?:i need|i['’]d like) you to\s+)(?:help me\s+)?"
)
_REQUEST = re.compile(
    rf"^{_ZH_REQUEST}(?:查(?:看|验)?|看(?:看)?|核对|检查|排查|调查|定位|修复|修一下|解决|重跑|复现|复核"
    r"|测试|验证|审核|审阅|评审|确认|更新|整理|处理|提交|发送|跟进|统计|回滚)"
    rf"|^{_EN_REQUEST}(?:check|review|investigate|fix|verify|debug|test|update|inspect|rerun|reproduce"
    r"|triage|confirm|compare|resolve|prepare|send|look\s+(?:at|into))\b",
    re.IGNORECASE,
)
_FOLLOW_UP = re.compile(
    rf"^{_ZH_REQUEST}(?:(?:继续\s*)?跟进|接手)"
    rf"|^{_EN_REQUEST}(?:continue\s+(?:to\s+follow up|following (?:this |it )?up)|keep\s+following up"
    r"|follow up|take\s+(?:(?:it|this|that)\s+)?over)\b",
    re.IGNORECASE,
)
_CHANGE_OF_VOICE = re.compile(
    r"^(?:不过|但是|但|接下来|现在)\s*|^(?:but|now|separately)\s+",
    re.IGNORECASE,
)
_BARE_ZH_REQUEST = re.compile(
    r"^(?:看看|(?:看|查|核对|检查|确认|测试)(?:一下|下)"
    r"|(?:处理|核对|排查|复核|跟进|接手|修复)(?!了|过|完|已经|结果|完成))"
)
_BARE_EN_REQUEST = re.compile(
    r"^(?:check|review|investigate|fix|verify|test|inspect|follow up|take over)\s+"
    r"(?!(?:is|was|has|will)\b)",
    re.IGNORECASE,
)
_REPLY_REQUEST = re.compile(
    r"^(?:(?:有或没有|有没有|有无)?都)?(?:请)?(?:回复|答复|反馈)(?:一下|下|我)"
)
_STATUS_ASK = re.compile(
    r"^(?:请问)?(?:大家|各位|你们?)?(?:手里|手上|当前|目前)(?:还)?有(?:哪些|什么)(?:任务|待办|事情|工单)"
)
_STATUS_CONTEXT = re.compile(
    r"待办|进行中|没(?:有)?完成|未(?:处理|完成)|\bpending\b", re.IGNORECASE
)
_WORK_OBJECT = re.compile(
    r"构建|编译|报错|故障|发布|部署|验收|日志|代码|仓库|工单|补丁|测试|流水线|配置|服务|接口|监控"
    r"|任务|待办|进度|功能|文档|日报|周报|报告|合同|预算|订单|账单|发票|客户|项目|排期"
    r"|\b(?:builds?|compilation|deployments?|releases?|ci|tests?|alerts?|logs?|pipelines?"
    r"|configs?|configuration|regressions?|bugs?|tickets?|incidents?|patches|patch|pull requests?"
    r"|repos?|repository|code|services?|apis?|reports?|docs?|documents?|contracts?|budgets?"
    r"|invoices?|orders?|projects?|(?-i:PRs?|MRs?))\b"
    r"|(?<!\w)#[1-9][0-9]*\b|/work_packages/[1-9][0-9]*\b",
    re.IGNORECASE,
)


def mentions_recipient(mentions: str, recipient: str) -> bool:
    return any(mention[1:].casefold() == recipient for mention in mentions.split())


def listed_assignment(text: str, recipient: str) -> bool:
    if not recipient:
        return False
    in_roster = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if _TASK_LIST.fullmatch(line):
            in_roster = True
            continue
        item = _ASSIGNMENT_ITEM.fullmatch(line)
        if not item:
            in_roster = False
            continue
        if mentions_recipient(item["names"], recipient) and (
            (in_roster and item["work"].rstrip().endswith("-"))
            or _DELIVERABLE.search(item["work"])
        ):
            return True
    return False


def clauses(text):
    # Quoted punctuation cannot introduce a new request from the sender.
    start = 0
    new_sentence = True
    for mark in _CLAUSE_MARK.finditer(text):
        if mark.lastgroup == "boundary":
            yield text[start : mark.start()].strip(), new_sentence
            start = mark.end()
            new_sentence = mark.group().strip(",") != ""
        elif _QUOTED_SENTENCE_END.search(mark.group()):
            quotation = text[start : mark.end()].strip()
            if _TEXT_ONLY.search(quotation):
                yield quotation, new_sentence
                start = mark.end()
                new_sentence = True
    yield text[start:].strip(), new_sentence


def classify(body: str, *, recipient: str = "", direct_message: bool = True) -> Intent:
    if len(body) > MAX_BODY_CHARS:
        return Intent.UNCLEAR
    text = _SPACE.sub(" ", normalize("NFKC", body)).strip()
    if not text or len(text) > MAX_BODY_CHARS:
        return Intent.UNCLEAR
    text = _GREETING.sub("", text, count=1)
    if not text:
        return Intent.OTHER

    recipient = recipient.casefold()
    background = _TEXT_ONLY.search(text) is not None
    reported = False
    open_relay = False
    work = not background and listed_assignment(text, recipient)
    new_voice = False
    addressed = direct_message or work
    work_context = False
    for clause, new_sentence in clauses(text):
        transition = _CHANGE_OF_VOICE.match(clause)
        message = clause[transition.end() :] if transition else clause
        voice_changed = transition is not None and (new_sentence or not open_relay)
        from_sender = (
            not reported
            or (new_sentence and not open_relay)
            or new_voice
            or voice_changed
        )
        new_voice = voice_changed and not message
        address = _ADDRESS.match(message) if recipient and from_sender else None
        if address:
            addressed = mentions_recipient(address["names"], recipient)
            message = message[address.end() :]
        if from_sender and addressed and _WITHDRAWN.match(message):
            return Intent.OTHER
        if _TEXT_ONLY.search(clause):
            reported = True
            open_relay = (
                open_relay or _OPEN_RELAY.search(clause) is not None
            ) and not clause.endswith(_QUOTE_END)
            continue
        if (
            from_sender
            and not background
            and recipient
            and _WORK_OBJECT.search(message)
        ):
            assignment = _EXPLICIT_ASSIGNMENT.search(message)
            if assignment and mentions_recipient(assignment["name"], recipient):
                work = True
                addressed = True
        if not from_sender or not addressed:
            work_context = False
            continue
        forms = (message,)
        if _BARE_ZH_REQUEST.match(message):
            forms += (f"请你 {message}",)
        if _BARE_EN_REQUEST.match(message):
            forms += (f"please {message}",)
        if (reported or not background) and any(
            _FOLLOW_UP.match(form) for form in forms
        ):
            work = True
            open_relay = False
        if not background:
            if (_REPLY_REQUEST.match(message) and work_context) or (
                _STATUS_ASK.match(message) and _STATUS_CONTEXT.search(text)
            ):
                work = True
            work_context |= _WORK_OBJECT.search(message) is not None
            for form in forms:
                request = _REQUEST.match(form)
                if request and _WORK_OBJECT.search(form, request.end()):
                    work = True
                    break
    if work:
        return Intent.WORK
    return Intent.OTHER if background or reported else Intent.UNCLEAR
