"""Lightweight route-B planner used only as an offline prototype.

It reads the user's *final transcript* (available before the realtime response
audio) and proposes one behaviour plan.  It is deliberately kept separate from
the realtime model: the plan is the single source for emotion, speech intent
and gesture.  This is a cue-based fallback, not the final long-term planner;
it must be judged on paraphrases and real conversations before deployment.
"""
from __future__ import annotations

import re

from . import plan

_POS = ('开心', '高兴', '快乐', '太棒', '真棒', '厉害', '可爱', '聪明', '机灵', '漂亮',
        '升职', '加薪', '第一名', '冠军', '赢了', '成功', '学会', '通过了', '满分',
        '拿到', '获得', '谢谢', '感谢', '喜欢', '爱你', '好乖', '真乖', '太好了')
_NEG = ('难过', '伤心', '哭', '委屈', '失落', '失败', '输了', '没考好', '不及格',
        '搞砸', '被骂', '生病', '难受', '崩溃', '烦', '好累', '孤单', '寂寞',
        '压力', '不舒服', '糟糕', '心情不好', '不开心', '失望', '遗憾', '紧张',
        '害怕', '焦虑', '担心')
_CURIOUS = ('神秘', '礼物', '惊喜', '秘密', '猜猜', '猜一猜', '新奇', '有趣', '奇怪',
            '发现', '发光', '外星', '第一次', '是什么', '什么呀', '好想知道', '你猜',
            '猜', '好奇')
_INSULT = ('笨', '傻', '蠢', '讨厌', '烦人', '坏蛋', '骗子', '欺负', '闭嘴', '走开',
           '滚', '丑', '笨鸭子')
_PRAISE = ('可爱', '聪明', '机灵', '厉害', '真棒', '好乖', '真乖', '喜欢你', '爱你',
           '漂亮', '帅', '好可爱', '真好', '你真好')
_GIFT = ('礼物', '惊喜', '送给你', '准备了神秘', '准备了个')
_TRICK = ('骗你的', '骗你', '开玩笑', '逗你', '其实没有', '什么都没有', '上当了')
_COMFORT = ('好啦', '好啦好啦', '对不起', '抱歉', '别难过', '不哭', '抱抱', '亲爱的',
            '真的有', '其实有', '小草莓', '补偿', '哄你')
_ACHIEVE = ('第一名', '冠军', '赢了', '成功', '升职', '加薪', '通过', '学会', '满分',
            '拿到', '获得', '考了', '完成了', '终于会')
_LOSS = ('输了', '失败', '没考好', '没拿到', '被拒绝', '搞砸', '不及格', '生病',
         '被骂', '分手', '没赢')
_QUESTION = ('?', '？', '吗', '为什么', '怎么', '什么', '哪', '几', '多少', '是不是',
             '能不能', '可不可以', '会不会')
_CONFUSED = ('不懂', '什么意思', '怎么回事', '为什么呢', '想不通')
_GREET = ('你好', '嗨', '早安', '晚安', '在吗', '在不在', '早上好')
_FACTUAL = ('等于几', '首都是', '几加几', '多少度', '几点', '天气')
_NEGATORS = ('不', '没', '没有', '别', '不要', '不是', '并非', '未', '无', '哪有')


def _normalise(text: str) -> str:
    return re.sub(r'\s+', '', text or '')


def _count(text: str, cues) -> int:
    """Count cues, but invert a nearby negation when the cue is negated."""
    total = 0
    for cue in cues:
        start = 0
        while True:
            i = text.find(cue, start)
            if i < 0:
                break
            before = text[max(0, i - 4):i]
            negated = any(before.endswith(n) for n in _NEGATORS)
            if negated:
                total -= 1
            else:
                total += 1
            start = i + len(cue)
    return total


def _plan_for(text: str, prior: dict | None = None) -> plan.TurnPlan:
    phone = _normalise(text)
    prior = prior or {}
    prior_emotions = prior.get('emotions') or {}
    prior_dominant = prior.get('dominant_emotion') or ''
    prior_cause = prior.get('cause') or ''
    positive = _count(phone, _POS)
    negative = _count(phone, _NEG)
    curious = _count(phone, _CURIOUS)
    insult = _count(phone, _INSULT)
    praise = _count(phone, _PRAISE)
    gift = _count(phone, _GIFT)
    trick = _count(phone, _TRICK)
    comfort = _count(phone, _COMFORT)
    achieve = _count(phone, _ACHIEVE)
    loss = _count(phone, _LOSS)
    question = _count(phone, _QUESTION)
    confused = _count(phone, _CONFUSED)
    greeting = _count(phone, _GREET)
    factual = _count(phone, _FACTUAL)

    def make(emotion, intensity, gesture, direction, speech_intent, style, cause, intent):
        return plan.TurnPlan(
            plan.Emotion(emotion, max(0.0, min(1.0, intensity))),
            plan.Speech(speech_intent, style),
            plan.Gesture(gesture, direction, 'speech_start' if gesture != 'none' else 'none'),
            intent, False, cause,
        )

    # 1) Being tricked after expecting a gift is a small hurt, not merely a
    #    keyword mapping: it depends on the prior curious/gift state.
    was_expecting = (prior_dominant == 'curious' or prior_emotions.get('curious', 0) > 0.2
                     or '礼物' in prior_cause or '礼物' in phone)
    if trick > 0 and was_expecting:
        return make('sad', 0.62, 'shake', None,
                    '期待落空，有点委屈，想小小抱怨一下；如果对方接着哄，就慢慢缓和',
                    'gentle', '本来正等着礼物，却被告知是骗人的，有点委屈', 'tricked')
    if comfort > 0 and (prior_dominant in ('sad', 'curious') or prior_emotions.get('sad', 0) > 0.2
                        or '小草莓' in phone or '真的有' in phone):
        return make('happy', 0.62, 'tilt', 'left',
                    '被哄后开心了一些，但还记得刚才的小委屈，语气柔和',
                    'warm', '被认真哄了，气消了一些，还留着一点小委屈', 'comforted')
    # Questions about the previous interaction should use the real prior state
    # before treating words like "委屈" as the user's own sadness.
    if question > 0 and prior_dominant and any(k in phone for k in ('刚才', '生气', '委屈', '开心', '难过', '心情')):
        keep = prior_dominant if prior_dominant in ('happy', 'sad', 'annoyed', 'caring', 'curious') else 'neutral'
        gesture = 'nod' if keep == 'happy' else ('tilt' if keep in ('sad', 'caring', 'curious') else 'none')
        return make(keep, max(0.35, min(0.65, prior_emotions.get(keep, 0.45))), gesture,
                    'left' if gesture == 'tilt' else None,
                    '回想刚才真实的心情，自然回答；不假装忘记，也不夸张',
                    'gentle' if keep in ('sad', 'caring') else 'natural',
                    '在回答关于刚才互动的问题，沿用之前的真实心情', 'recall')
    # 2) Other people's sadness needs care, never a mechanical shake.
    if loss > 0 or (negative > 0 and ('心情不好' in phone or '难过' in phone or '累' in phone
                                      or '哭' in phone or '委屈' in phone or '压力' in phone
                                      or '生病' in phone or '失败' in phone)):
        return make('caring', 0.68, 'tilt', 'left',
                    '先安静听对方说，温和安慰，不急着讲道理',
                    'gentle', '用户说自己难过或受挫，先陪着、温和回应', 'user_sad')
    # 3) Insults/teasing aimed at the duck -> a little annoyed, playful pushback.
    if insult > 0:
        return make('annoyed', 0.58, 'shake', None,
                    '有点不服气，调皮地反驳，但不过分凶',
                    'playful', '被说笨/被逗了，有点不服气', 'teased')
    # 4) Gift/secret -> curious and a questioning tilt.
    if gift > 0 or curious > 0:
        return make('curious', 0.82, 'tilt', 'right',
                    '眼睛一亮，好奇又期待，想追问是什么',
                    'excited', '听到神秘礼物或新鲜事，好奇心被勾起来', 'curious')
    # 5) Congratulate/achievement -> happy and proud, natural nod.
    if achieve > 0 or ('终于' in phone and positive > 0):
        return make('proud', 0.82, 'nod', None,
                    '替对方高兴，带点小得意地祝贺，想听更多细节',
                    'excited', '用户分享了好消息，真心为对方高兴', 'celebrate')
    if praise > 0 or positive > 0:
        return make('happy', 0.72, 'nod', None,
                    '被夸得开心，有点小得意，轻松接话',
                    'playful', '被夸了，心里美滋滋的', 'praised')
    if greeting > 0:
        return make('happy', 0.62, 'nod', None,
                    '开心地打个招呼，像见到熟人一样自然',
                    'playful', '对方来打招呼了，很开心', 'greet')
    # 7) Facts/questions: stay calm rather than inventing an emotion.
    if factual > 0 or (question > 0 and confused == 0 and positive <= 0 and negative <= 0):
        return make('neutral', 0.25, 'none', None,
                    '直接、自然地回答问题；普通问答不需要动作',
                    'natural', '普通问答，不需要额外动作', 'answer')
    if confused > 0:
        return make('confused', 0.58, 'tilt', 'left',
                    '有点没听懂，歪头请对方再说清楚一点',
                    'natural', '没完全听懂，有点疑惑', 'confused')
    if negative > 0:
        return make('caring', 0.6, 'tilt', 'left',
                    '温和回应，先关心对方',
                    'gentle', '感觉对方不太好，先关心一下', 'user_sad')
    # 7) No strong cue: stay close to the previous mood so it does not
    #    suddenly reset every turn; plain chat may have no action.
    if prior_dominant and prior_dominant not in ('neutral', ''):
        keep = prior_dominant
        intensity = max(0.25, min(0.7, prior_emotions.get(keep, 0.4)))
        action = {'happy': 'nod', 'proud': 'nod', 'curious': 'tilt',
                  'confused': 'tilt', 'caring': 'tilt', 'sad': 'none',
                  'annoyed': 'none'}.get(keep, 'none')
        direction = 'right' if keep in ('curious', 'confused') else ('left' if keep == 'caring' else None)
        return make(keep, intensity, action, direction,
                    '自然地接着聊，保留刚才的心情，但不要生硬重复',
                    'natural', '延续上一轮的互动，没有特别的新事件', 'continue')
    return make('neutral', 0.2, 'none', None,
                '自然、轻松地回应，不需要为了显得活泼而强行做动作',
                'natural', '普通聊天，没有明显情绪变化', 'chat')


def analyze(text: str, prior: dict | None = None) -> plan.TurnPlan:
    """Public entry; raises on empty input so callers can skip the turn."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError('empty transcript')
    return _plan_for(text, prior)


def plan_instruction(turn_plan: plan.TurnPlan) -> str:
    """Short pre-response instruction for the realtime model (route B)."""
    e = turn_plan.emotion
    g = turn_plan.gesture
    names = {'neutral': '平静', 'happy': '开心', 'curious': '好奇', 'confused': '疑惑',
             'proud': '得意', 'sad': '委屈', 'caring': '关心', 'annoyed': '小脾气'}
    actions = {'none': '不做额外动作', 'nod': '想自然点头', 'tilt': '想轻轻歪头',
               'shake': '想轻轻摇头', 'look_side': '想向旁边看'}
    return (
        f'本轮内部行为计划（已经由小鸭自己决定，不用再调用工具）：'
        f'情绪={names.get(e.name, e.name)}（强度 {e.intensity:.2f}），'
        f'原因={turn_plan.cause}；{actions.get(g.type, g.type)}。'
        f'请只负责把话自然说出来，语气和内容必须符合这个情绪与意图：{turn_plan.speech.intent}；'
        '不要读出“情绪/动作/计划”这些词，也不要虚构自己做了没做的事。'
    )


def speech_hint(turn_plan: plan.TurnPlan) -> str:
    """Short hint so speech matches the action the body is about to perform."""
    names = {'neutral': '平静', 'happy': '开心', 'curious': '好奇', 'confused': '疑惑',
             'proud': '得意', 'sad': '委屈', 'caring': '关心', 'annoyed': '小脾气'}
    actions = {'none': '', 'nod': '会点头', 'tilt': '会歪头',
               'shake': '会摇头', 'look_side': '会转头看旁边'}
    mood = names.get(turn_plan.emotion.name, turn_plan.emotion.name)
    gesture = actions.get(turn_plan.gesture.type, '')
    if gesture:
        return (f'本轮情绪：{mood}；身体{gesture}。直接用一句自然的话回应，'
                '语气要配这个情绪；别反问要不要做动作，别说反动作，别解释情绪。')
    return (f'本轮情绪：{mood}；这次不做动作。直接用一句自然的话回应，'
            '语气要配这个情绪；别主动提动作，别解释情绪。')
