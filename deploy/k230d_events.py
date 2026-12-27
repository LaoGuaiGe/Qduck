"""One conservative strong gesture from the duck's own cumulative reply.

The playback observer supplies only voice eligibility and tilt direction.
Missing text never delays playback or affects the independent light motion.
"""
import re
import time


# Reject quoted speech, speculation, polarity changes and discussion of motion.
# Never search arbitrary words for "对", "不" or "好".
_UNSAFE = re.compile(
    r"""["'“”‘’「」『』《》:：]|(?:他|她|他们|她们|别人|有人|大家|老师)(?:也|曾经|曾)?说"""
    r'|据说|原话|比如|举例|复述|引用|假如|如果|要是|假设|好像|可能|也许|或许|未必|说不定'
    r'|不一定|不能说|并非|不是不|不是说|没有说|不见得|才怪|反话|开玩笑|难道|以为'
    r'|但|不过|可是|然而|其实|反而|转念|改口|更正|说错|说反|等等|等一下|我是说|收回'
    r'|(?:不|不对)[，,](?:是|应该|我|改成)|(?:说|讲|问|回答)道?[，,]|转述'
    r'|点头|摇头|歪头|动头|别动|不要动|别点|别摇|动作|停下来')
_CLAUSE = re.compile(r'([^，。！？；,.!?;…]+)([，。！？；,.!?;…]*)')
_PARTICLE = r'(?:的|了)?[呀啊啦呢哦哟嘛吧哇哈]{0,2}'
_AGREE = re.compile(
    r'(?:(?:对|对对|没错|是|是这样|是这么回事|确实|确实如此|就是这样|正是如此|好|好的|没问题)'
    r'|(?:那|这)?(?:当然|完全|肯定|一定)?(?:可以|没错|没问题|能行|是的)'
    r'|(?:这点)?我(?:也|很|完全|非常|真心|确实)?(?:赞同|同意|支持|认同|赞成)'
    r'(?:你|你的(?:看法|想法|意见|建议|观点|说法|决定)|这个(?:办法|想法|方案))?'
    r'|(?:你|您)?(?:说|答|做|猜)(?:得|的)?(?:很|真|完全)?(?:对|正确|有道理|没错)'
    r'|(?:我|我已经|已经)?(?:收到|懂了|懂啦|明白|明白了|知道了|理解了|听明白了|听懂了|听到了|记住了)'
    r'|我(?:也|也是)?这么(?:觉得|想)|好嘞|好哒|行啊|行呀|可以的)'
    + _PARTICLE)
_PRAISE = re.compile(
    r'(?:(?:你|您|他|她|这|那|这个|这次|这也|那也|这个办法|这个主意|这个想法|这办法)?'
    r'(?:做得|干得|答得|说得|表现得|想得|做的)?(?:也|可|可真|真的|实在|确实|简直)?'
    r'(?:很|真|真是|太|挺|非常|特别|超级|这么|好)?'
    r'(?:厉害|棒极了|棒|优秀|出色|了不起|精彩|不错|漂亮|完美|有创意|有进步)'
    r'|(?:你|您)?(?:做|干|说|答)得(?:真|太|很|非常)?好|太好了|(?:真心)?恭喜你)'
    + _PARTICLE)
_DENY = re.compile(
    r'(?:(?:这|那|这个|那个|答案|这个答案|这个说法|这样)?(?:当然|肯定|绝对|可|可真|完全|并)?'
    r'(?:不对|不是|错了|不正确|不可能|不是真的|没有这回事|不成立|不太对|不一样)'
    r'|我(?:可|也|并|真|完全)?(?:不同意|不赞成|不认同|不支持|不这么认为|不这么想)'
    r'(?:你|你的(?:看法|想法|意见|建议|观点)|这种说法|这个观点|这样做|这么做)?)'
    + _PARTICLE)
_REFUSE = re.compile(
    r'(?:(?:这|那|这样|这么做)?(?:可|当然|肯定|绝对|真的|恐怕)?(?:不行|不可以|不能|做不到|不允许)'
    r'|我(?:可|真的|实在|也|并|坚决|恐怕)?(?:拒绝|做不到|不想|不愿意|不能|没法|无法)'
    r'(?:去|答应|答应你|接受|这么做|这样做|帮你|帮你做这个|同意|参加|告诉你)?)'
    + _PARTICLE)
_PUZZLED = re.compile(
    r'(?:我)?(?:也|还是|有点|真的|还|有些|有点儿)?(?:没听清楚?|没听明白|没听懂|没弄明白|'
    r'没明白|不太明白|不明白|不知道|不太清楚|不清楚|有点疑惑|疑惑|困惑|听不懂|好奇|搞不懂|糊涂)'
    + _PARTICLE)
_QUESTION = re.compile(
    r'(?:(?:咦|诶|啊|嗯)?(?:这|那|你|你刚才|你刚刚|你指的|你说的|你说|刚才|比的)?'
    r'(?:是|说|指的是|说的是|是在|在哪里)?(?:怎么|什么|哪|谁|为啥|为什么|几时|啥|何时).{0,16}'
    r'|真的假的|(?:你)?(?:能|可以)(?:不能|不可以)?再说(?:一遍|一次)(?:吗|么)?)')


def _meaning(clause, end):
    if clause in ('对了', '对啦', '好了', '是了', '好吧', '对吧', '是吧', '不是吧'):
        return None
    if '?' in end or '？' in end:
        if _QUESTION.fullmatch(clause):
            return 'tilt', 'question'
        return None
    if _PUZZLED.fullmatch(clause):
        return 'tilt', 'puzzled'
    if _DENY.fullmatch(clause):
        return 'shake', 'deny'
    if _REFUSE.fullmatch(clause):
        return 'shake', 'refuse'
    if _PRAISE.fullmatch(clause):
        return 'nod', 'praise'
    if _AGREE.fullmatch(clause):
        return 'nod', 'agree'
    return None


class ReplyCue:
    def __init__(self):
        self._prefix = ''
        self._pending = None
        self._closed = False
        self._origin = -1
        self._needed = 0
        self._expires = 0.

    def update(self, text):
        if self._closed or not isinstance(text, str) or not text:
            return
        # Work stays bounded even for a long reply. Never reuse a candidate
        # after a transcript revision or after contradictory new information.
        if len(text) > 192:
            self._closed = True
            return
        text = ''.join(text.split())
        if text == self._prefix:
            return
        if not text.startswith(self._prefix) or _UNSAFE.search(text):
            self._closed = True
            self._pending = None
            return
        self._prefix = text
        parts = list(_CLAUSE.finditer(text))
        self._pending = None
        if not parts or '…' in text:
            return
        last = parts[-1]
        clause, end = last.groups()
        meaning = _meaning(clause, end)
        tentative = not end
        # A short explanation may arrive together with the opening answer.
        # Never reach back across a sentence or over contradictory wording.
        if not meaning and len(parts) > 1:
            before = parts[-2]
            if (before.group(2) not in (',','，') or len(clause) > 10
                    or clause.startswith(('不', '没', '但', '错', '等', '换', '却', '又', '才'))
                    or any(ch in end for ch in '?？')):
                return
            first = _meaning(*before.groups())
            if first is None or first[1] not in ('agree','deny','refuse'):
                return
            last, meaning = before, first
            tentative = len(clause) < 2
        elif meaning:
            if not end and (len(clause) < 2 or clause in ('可以','不是','不对','没有','当然')
                            or clause.endswith(('不知道','不清楚','吧'))):
                return
            if end in (',','，') and meaning[1] in ('agree','deny','refuse'):
                tentative = True
        else:
            return
        if last.start() < self._origin:
            return
        if last.start() > self._origin:
            self._origin = last.start()
            self._expires = time.monotonic() + .85
            self._needed = 8 if tentative else 0
        if not tentative:
            self._needed = 0
        self._pending = meaning

    def pick(self, acoustic):
        if self._closed or not self._pending:
            return None
        if time.monotonic() >= self._expires:
            self._pending = None
            return None
        # A gap cannot trigger the pending gesture. Fresh voiced frames can.
        if acoustic is not None and not acoustic[0]:
            return None
        # Stable, unpunctuated prefixes need several voiced frames of evidence.
        # No sleep or audio hold. Strong completed answers can act immediately.
        if self._needed:
            self._needed -= 1
            return None
        pose, reason = self._pending
        if pose == 'tilt':
            left = acoustic[1] < 0 if acoustic is not None else reason == 'puzzled'
            pose = 'tilt_left' if left else 'tilt_right'
        self._closed = True
        return pose, reason


# Only a complete instruction from this call's final *user* transcript can
# change these bindings. Keys separate the speaker from a literal password
# and distinguish both from the meaning of an answer.
_LABEL = {'nod': '点头', 'shake': '摇头', 'tilt_left': '向左歪头',
          'tilt_right': '向右歪头', 'look_left': '向左看', 'look_right': '向右看'}
_KINDS = {'yes': '肯定', 'no': '否定', 'praise': '夸奖', 'puzzle': '疑惑', 'understood': '听懂',
          'user': '用户口令', 'duck': '你的口令'}
_STOP_RULE = re.compile(
    r'(?:那|好|好了)?(?:我们|咱们|你|请你?)?(?:现在|先|就|还是)?'
    r'(?:(?:忘掉|忘记|取消|撤销|清除|删除|停止|结束|解除|作废|不要|不用|别用|不用再按)'
    r'(?:之前|刚才|前面|刚刚|原来|这个|上面|所有|全部|这些|那个)?的?(?:所有|全部)?'
    r'(?:动作|游戏|判断题?)?(?:约定|规则|口令|游戏|暗号|模式|指令)(?:了|吧)?'
    r'|(?:不|别)玩(?:了|啦|这个了|游戏了)?|(?:约定|游戏|规则)(?:取消|结束|作废)了?|取消|撤销)')
_CONTROL = re.compile(
    r"""["'“”‘’「」『』《》:：]|(?:他|她|别人|有人|老师|大家)说|你刚才说|例如|比如|举例|复述|转述|引用"""
    r'|假设|可能|也许|或许|不确定|别|不要|不用|取消|撤销|停止|停下|禁止|不准|不许'
    r'|不要动|动头|动作|点.{0,3}头|摇.{0,3}头|歪.{0,3}头|[左右]边?看|改口|说错|改成|等等|等一下')
_GREETING = re.compile(r'^(?:嗯+|哦+|诶|哎|啊|呃|嗨|哈喽|你好呀?|小鸭子?|鸭鸭|easyduck|那好|好了|好的|好)+')
_START = re.compile(
    r'(?:那|好了|好)?(?:我们|咱们|现在)?'
    r'(?:从现在开始|接下来|以后|之后|现在|下次|以后每次)?'
    r'(?:(?:来?玩|来|做)(?:一个|个|一下)?)?(?:对错|真假|判断题?|问答|口令|猜谜|答题)?(?:游戏|题)?'
    r'(?:(?:重新|先|来|做个)?(?:约定|说好|定个规则)(?:一下|好)?|记住|(?:游戏)?规则是|改成|改为|换成|改一下|反过来)?')
_FINISH = re.compile(
    r'(?:好不好|行不行|可不可以|可以吗|行吗|好吗|能做到吗|准备好了吗|知道了吗|明白了吗|记住了吗|吧|啊)$')
# Check the purpose of an introductory clause separately from its wording.
_INVITE = re.compile(r'玩|游戏|约定|约好|定个?规则|挑战|来一局|互动|试试|试一下|开始|来猜|问答|说好')
_PROPOSE = re.compile(r'能|可以|想|来|愿意|一起|再玩|要不要|好不好|好吗|试试|现在|接下来|开始|定个|约定一下')
_FRAME_UNSAFE = re.compile(
    r"""["'“”‘’「」『』《》]|他|她|别人|老师|人家|小朋友|说过|听说|据说|有人|曾经|以前|上次|之前|刚才|那次|过去"""
    r'|昨天|昨日|当时|回忆|回顾|玩过|玩了|玩笑|听过|这样吗|说(?!好)|原话|讲|喊|念|转述|举例|告诉|引用'
    r'|复述|模仿|听到|听见|解释|比如|例如|假如|假设|假定|假装|如果|要是'
    r'|可能|也许|或许|据|不|没|别|禁止|拒绝|停止|结束|忘记|取消|改口|撤|收回|等等|算了|作废|更正'
    r'|怎么|为什么|什么|哪|谁|记得|是否|还是|或者|对吗|真的吗|问你|问一下|摇|歪|转头|摆头|看[左右]|[左右]看')
_TAIL = re.compile(r'(?:那|就|现在|然后)?(?:我们|咱们)?(?:开始|开始玩|准备好了|这么定了|这样说好|按这个来|可以|好|谢谢你?)(?:吧|啦|了|哦|啊)?')
_MOTION = re.compile(r'点.{0,4}头|摇.{0,4}头|歪.{0,4}头|[左右](?:边|面|侧)?看|看.{0,3}[左右]')
_JOIN = re.compile(r'(?:然后|接着|反之|另外|同时|还有)?')
_TERM = re.compile(
    r'(?:如果|当|只要|要是|每当|每次)?'
    r'(?:(?:(?:你觉得|你认为|你判断|我说[得的]|我答[得的]|我是|答案|你?回答|你)?(?:是)?)'
    r'(?:(?P<yes>正确|对|没错|同意|赞同|肯定|是|真的?)|(?P<no>错误|不正确|不对|错|不同意|不赞同|否定|不是|假的?)'
    r'|(?P<praise>表扬我|夸我|夸奖我|夸奖|表扬)|(?P<puzzle>没听懂|没听清|听不懂|不明白|疑惑|困惑|不懂|不知道)'
    r'|(?P<understood>听懂|听明白|明白|理解|懂了))(?:了|的)?'
    r'|(?P<who>我说|我喊|我念|我讲|你?听(?:到|见)(?:我说)?|你说|你回答|你讲|你喊)(?P<word>[\u3400-\u9fffa-z0-9]{1,16}?))'
    r'(?:的时候|的话|时|之后)?(?P<link>(?:那|请)?(?:你)?(?:就|则|要|请|需要|应该|给我|改成|改为|换成)?)'
    r'(?P<pose>(?P<nod>点(?:点|一?下|个|一?次)?头)|(?P<shake>摇(?:摇|一?摇|一?下|个|一?次)?头)'
    r'|(?:把头)?(?:往|向|朝)?(?P<side>[左右])?(?P<tilt>歪(?:一?歪|一?下|个)?头)'
    r'|(?:转头)?(?:往|向|朝)?(?P<look>[左右])(?:边|面|侧)?看(?:看|一看|一下)?'
    r'|看(?:看|一看|一下)?(?P<target>[左右])(?:边|面|侧)?)'
    r'(?:一下|一次)?')


def _compact(text):
    return re.sub(r'[，。！？、,.!?；;\s]', '', text.lower()) if isinstance(text, str) else ''


def _invitation(body, end):
    if _MOTION.search(body):
        return False
    if re.search('[?？]', end) and re.search(r'规则|约定', body) and not re.search(
            r'定个|来|玩|能|可以|要不要|约定一下|好不好|好吗', body):
        return False
    if _START.fullmatch(_GREETING.sub('', _FINISH.sub('', body))):
        return True
    if not (_INVITE.search(body) and _PROPOSE.search(body)):
        return False
    body = re.sub(r'能不能|可不可以|要不要|想不想|愿不愿意', '', body)
    return not _FRAME_UNSAFE.search(body)


def _parse_rules(text):
    # Only trim invitation and confirmation clauses at the edges. Every
    # remaining word must be part of one contiguous, complete set of terms.
    text = ''.join(text.lower().split()).replace('、', '，')
    clauses = _CLAUSE.findall(text)
    first, last = 0, len(clauses)
    while first < last and _invitation(*clauses[first]):
        first += 1
    while first < last:
        body, end = clauses[last - 1]
        if not (_FINISH.fullmatch(body) or (_TAIL.fullmatch(body) and not re.search('[?？]', end))):
            break
        last -= 1
    core = clauses[first:last]
    if not core:
        return None
    for i, (body, end) in enumerate(core):
        if re.search('[?？]', end) and (i != len(core)-1 or not _FINISH.search(body)):
            return None
    raw = ''.join(body for body, _ in core)
    message = _GREETING.sub('', raw)
    offset = len(message) - len(raw)
    breaks = set()
    for body, _ in core:
        offset += len(body)
        breaks.add(offset)
    message = _FINISH.sub('', message)
    start = pos = _START.match(message).end()
    rules = {}
    while pos < len(message):
        if rules:
            pos = _JOIN.match(message, pos).end()
        term = _TERM.match(message, pos)
        if not term or len(rules) >= 8:
            return None
        pos = term.end()
        if term['word']:
            word = term['word']
            if (not term['link'] or _CONTROL.search(word)
                    or any(term.start('word') < boundary < term.end('word') for boundary in breaks)
                    or re.search('或者|还是|然后|你就|不说|不是|不动|不做|^停$|^算了$', word)):
                return None
            key = ('duck' if term['who'] in ('你说', '你回答', '你讲', '你喊') else 'user', word)
        else:
            if not term['link'] and not rules and not first and not start and pos == len(message):
                return None
            key = (next(k for k in ('yes', 'no', 'praise', 'puzzle', 'understood') if term[k]), '')
        if key in rules:
            return None
        if term['nod'] or term['shake']:
            pose = 'nod' if term['nod'] else 'shake'
        elif term['tilt']:
            pose = 'tilt_right' if term['side'] == '右' else 'tilt_left'
        else:
            pose = 'look_right' if (term['look'] or term['target']) == '右' else 'look_left'
        rules[key] = pose
    return rules


class Agreements:
    """One instance per call. Replace the bindings atomically, never in place."""

    def __init__(self):
        self.clear()

    def clear(self):
        self._rules = {}

    @property
    def active(self):
        return bool(self._rules)

    @staticmethod
    def cancel(text):
        return (isinstance(text, str) and len(text) <= 192 and not re.search('[?？]', text)
                and bool(_STOP_RULE.fullmatch(_GREETING.sub('', _compact(text)))))

    def apply(self, text):
        if not isinstance(text, str) or not text:
            return None
        if len(text) > 192:
            return 'reject'
        if self.cancel(text):
            self.clear()
            return 'cancel'
        message = _compact(text)
        if (_GREETING.sub('', message) in ('反过来', '反过来吧', '现在反过来', '换一下', '交换一下')
                and self.active and not re.search('[?？]', text)):
            if len(self._rules) != 2:
                return 'reject'
            self._rules = dict(zip(self._rules, reversed(tuple(self._rules.values()))))
            return 'change'
        if not _MOTION.search(message):
            return None
        updates = _parse_rules(text)
        if not updates:
            return 'reject'
        rules = {**self._rules, **updates}
        if len(rules) > 8:
            return 'reject'
        status = 'change' if self.active else 'set'
        self._rules = rules
        return status

    def prompt(self):
        if not self.active:
            return ''
        summary = '，'.join(_KINDS[kind] + '时' + _LABEL[pose]
                           for (kind, literal), pose in self._rules.items() if not literal)
        hint = ('需要判断时，开口先说“对，”或“不对，”再自然解释一句，别只说一个字。'
                '题目没说完整就先追问，别替用户补条件或答案。拿不准就直说。'
                if ('yes', '') in self._rules or ('no', '') in self._rules else '')
        return ('本次通话有动作约定，动作由设备处理。不要播报动作名，不复述动作，不声称已执行。'
                + hint + (summary + '。' if summary else ''))

    def match_user(self, text):
        if (self.active and isinstance(text, str) and len(text) <= 32
                and not re.search(r'[?？]', text)):
            return self._rules.get(('user', ''.join(text.lower().split()).rstrip('。.!！')))

    def reply(self, text):
        if not self.active:
            return ReplyCue()
        return _AgreedReply(self._rules, text)


_CLAIM = re.compile(r'^(?:我)?(?:已经)?(点头|摇头)了[，,。.！!]')
_FILLER = re.compile(r'^(?:(?:嗯|哦|噢|啊|呃|诶|哎|唔|呀|嘿|哈喽|你好)[，,。.!！]*)+')
_UNDERSTOOD = re.compile(
    r'(?:我)?(?:已经|都|全|现在|这次)?(?:听懂|听明白|理解|明白|懂了)' + _PARTICLE)
_ANSWER = re.compile(
    r'(?:这题|这一题|这道题|这个答案|这个说法|这句话|这个|答案|这|你说的)?'
    r'(?:完全|当然|肯定|确实)?(?:是)?'
    r'(?:(?P<yes>正确|对|没错|真的?|是)|不正确|不对|错|错误|假的?|不是)(?:的|了)?[啊呀哦啦呢]?')
_RECONSIDER = re.compile(
    r'[?？…]|别|没有让我|算了|等下|不太确定|不确定|不肯定|猜的|我猜|'
    r'怎么|为何|为什么|不算|未必|不敢|可不是|不应该|不敢说|或者|还是|才对|[吗么吧](?:[，,。.！!]|$)')
_QUESTION_END = re.compile(r'(?:对不对|对吗|对么|对吧|是吗|是不是|正确吗|没错吧|吗|么|吧)$')
_INTRO = re.compile(r'^(?:首先|然后|那么|那|接下来|再问你|请问|你觉得|你认为|我觉得|我认为|我说|我问你|所以|嗯)+')
_JUDGMENT = re.compile(r'(?:对不对|是不是|对吗|对么|对吧|没错吧|正确吗|同意吗|赞同吗|是(?:对|错|正确|错误)的)$')
_OPEN_QUESTION = re.compile(r'谁|什么|多少|怎么|哪|为什么|啥|如何|还是|或者|几时|几点')
_SHORT_FINAL = re.compile(r'(?:对|错|没错|不对|是的|对的|错的|错了|正确|错误|是对的|是错的)[。.!！]?')
_PREDICATE = re.compile(r'(.{1,36}?)(不|没)?(是|等于|在|属于|有|能|会|喜欢|可以|需要)(.{1,36})')
_VERDICT = re.compile(r'(?:就是|是)(?P<value>正确|错误|对|错|不对|不正确)(?:的|了)?$')


def _proposition(text):
    # Compare the subject, predicate and object the duck actually used.
    # This neither solves the question nor assumes any gesture was made.
    text = _INTRO.sub('', text)
    text = re.sub(r'就是(?=等于|在|属于|有|能|会|喜欢|可以|需要)', '', text)
    return _PREDICATE.fullmatch(re.sub(r'就(?=是|等于|在|属于|有|能|会|喜欢|可以|需要)', '', text))


def _answer_kind(question, clause, end):
    if _UNDERSTOOD.fullmatch(clause):
        return 'understood'
    answer = _ANSWER.fullmatch(clause)
    if answer and clause not in ('对了', '对啦', '是了'):
        return 'yes' if answer['yes'] else 'no'
    meaning = _meaning(clause, end)
    if meaning:
        return {'agree': 'yes', 'deny': 'no', 'refuse': 'no', 'praise': 'praise',
                'puzzled': 'puzzle'}.get(meaning[1])
    if question:
        statement = _proposition(clause)
        if (statement and statement[1] == question[1] and statement[3] == question[3]
                and statement[4] == question[4]):
            return 'yes' if bool(statement[2]) == bool(question[2]) else 'no'
    return None


def _echo_kind(question, parts):
    # Match what the speaker actually asserted, never complete or solve a
    # fragment. A verdict can qualify a repeated proposition in the same
    # clause or follow immediately after it.
    body, end = parts[0]
    verdict = _VERDICT.search(body)
    if verdict:
        subject = body[:verdict.start()]
        if subject and _answer_kind(question, subject, '') == 'yes' and _proposition(subject):
            return _answer_kind(None, verdict['value'], ''), 1
    elif len(parts) > 1 and end in ('，', ',') and _proposition(body):
        if (_answer_kind(question, body, end) == 'yes' and _ANSWER.fullmatch(parts[1][0])
                and parts[1][0] not in ('是', '不是')):
            return _answer_kind(None, *parts[1]), 2
    return None


class _AgreedReply(ReplyCue):
    """Bind one answer and one immutable-by-replacement snapshot to this run."""
    def __init__(self, rules, user):
        super().__init__()
        self._rules = rules
        if not isinstance(user, str) or not user or len(user) > 192 or _CONTROL.search(user):
            self._closed = True
            return
        user = _FILLER.sub('', _compact(user))
        statement = _QUESTION_END.sub('', user)
        self._tagged = _VERDICT.search(statement)
        if self._tagged:
            statement = statement[:self._tagged.start()]
        self._question = _proposition(statement)
        if self._tagged and not self._question:
            self._closed = True
            return
        self._judgment = bool((_JUDGMENT.search(user) or self._question) and not _OPEN_QUESTION.search(user))

    def short_final(self, text):
        """Only for a just-finished, voiced, short run verified by playback."""
        if (self._closed or not self._judgment or not isinstance(text, str) or len(text) > 16
                or not _SHORT_FINAL.fullmatch(_FILLER.sub('', ''.join(text.split())))):
            return None
        answer = _FILLER.sub('', _compact(text))
        if (_answer_kind(None, answer, ''), '') not in self._rules:
            return None
        self.update(text)
        if (self._closed or not self._pending or self._pending[1] != 'agreement'
                or time.monotonic() >= self._expires):
            return None
        self._closed = True
        return self._pending

    def update(self, text):
        if self._closed or not isinstance(text, str) or not text:
            return
        if len(text) > 192 or not text.startswith(self._prefix):
            self._closed = True
            return
        if text == self._prefix:
            return
        self._prefix = text
        self._pending = None
        text = ''.join(text.lower().split())
        literal = self._rules.get(('duck', text.rstrip('。.!！'))) if text.endswith(tuple('。.!！')) else None
        text = _FILLER.sub('', text)
        claim = _CLAIM.match(text)
        if claim:
            text = text[claim.end():]
        # Cumulative partials can be just the first few letters of a claim.
        # Do not close the run before its content arrives.
        if not text or _UNSAFE.search(text) or _RECONSIDER.search(text):
            return
        parts = list(_CLAUSE.findall(text))
        if not parts:
            return
        # Whole-word passwords need a boundary. Short answer stems can still
        # turn into unrelated words ("对手", "不是吗"). A full assertion or
        # matched proposition needs no trailing period or transcript.done.
        echo = _echo_kind(self._question, parts) if self._question else None
        kinds = [_answer_kind(self._question, body, end) for body, end in parts]
        if echo:
            polarity, count = echo
            kinds[:count] = [polarity] * count
        elif (self._tagged and kinds[0] == 'yes' and _proposition(parts[0][0])
              and not _ANSWER.fullmatch(parts[0][0])):
            # Even a comma after an echoed statement may lead into "是错的".
            # A reported gesture cannot supply that missing verdict.
            return
        kind = kinds[0]
        body, end = parts[0]
        short = not end and body in ('对', '错', '不对')
        if not end and not short and (len(body) < 2 or body in ('不是', '当然', '可以', '没有')):
            return
        if any(k and k != kind for k in kinds):
            return
        pose = self._rules.get((kind, ''))
        if not end and self._rules.get(('duck', text), pose) != pose:
            return
        if short and (not self._judgment or not pose or claim):
            return
        reason = 'agreement'
        if literal:
            if pose and literal != pose:
                return
            pose = literal
        if not pose:
            # Literal passwords and unrelated agreements do not mute a clear
            # expression. Ordinary gestures still use the normal cooldown.
            natural = _meaning(body, end)
            if (claim or not natural or natural[1] not in ('agree', 'deny', 'refuse', 'praise')
                    or body in ('好', '好的', '好啊', '行啊', '收到', '好嘞')):
                return
            pose, reason = natural
        if claim and _LABEL[pose] != claim[1]:
            return
        if any(not k and re.search('不|没|错误|错了|反对', body)
               for k, (body, _) in zip(kinds, parts)):
            return
        if self._origin < 0:
            self._origin = 0
            self._expires = time.monotonic() + .85
            # A single syllable may grow into another word. Only count
            # voiced playback frames, never wait on the audio path.
            self._needed = 6 if short else 0
        # A comma or particle added to a live one-syllable prefix can still
        # be followed by a correction or a question in the very next chunk.
        if (self._needed and not short and len(parts) == 1 and end in ('', ',', '，')
                and _SHORT_FINAL.fullmatch(body)):
            self._needed = 6
        elif not short:
            self._needed = 0
        self._pending = pose, reason
