"""PC prototype of route-B semantic intent analysis using the cached
bge-small-zh embedding model.

This module does not download a model or call a cloud API.  It requires the
optional PC packages ``sentence-transformers`` and ``torch``; when they or the
cached model are unavailable, callers should fall back to ``perception.py``.
It is a classifier, not a conversational model: the realtime voice model still
produces the actual reply.
"""
from __future__ import annotations

import glob
import os
from pathlib import Path


from . import plan

LABEL_ANCHORS = {
    'greet': ['你好呀', '嗨，在吗', '早上好', '晚安', '你好，小鸭'],
    'praise': ['你今天真可爱', '你真聪明', '你好棒', '我喜欢你', '你真好', '你真乖'],
    'positive': ['我好开心啊', '我今天特别开心', '我太高兴了', '今天真开心',
                 '我心情超好', '好耶', '太棒了'],
    'celebrate': ['我今天拿了第一名', '我升职了', '我考试成功了', '我终于学会游泳了',
                  '我赢了比赛', '我拿到奖了', '我考了满分'],
    'gift': ['我给你准备了神秘礼物', '我有一个惊喜要告诉你', '猜猜我给你准备了什么',
             '我有个秘密', '你猜我买了什么'],
    'tease': ['你是一只笨鸭子', '你真笨', '你好傻', '你讨厌', '你是个笨蛋', '你真丑'],
    'user_sad': ['我今天心情不好', '我很难过', '我失恋了', '我考试没考好', '我输了比赛',
                 '我压力好大', '我好累', '我想哭', '我生病了', '今天比赛输了',
                 '我明天要考试，好紧张', '我好紧张', '我好害怕', '我有点担心'],
    'trick': ['骗你的，其实什么都没有', '我是骗你的', '刚才逗你的', '其实没有礼物',
              '你上当了'],
    'comfort': ['好啦好啦，真的有', '别难过，我逗你的', '对不起，我骗了你',
                '其实有礼物，给你小草莓', '我错了，哄哄你'],
    'factual': ['九加六等于几', '中国的首都是哪里', '今天天气怎么样', '1加1等于几',
                '现在几点', '马有几条腿'],
    'recall': ['你刚才是不是有点委屈', '你刚才是不是生气了', '你刚才心情怎么样',
               '你还记得刚才发生了什么吗', '你刚才是不是有点难过'],
    'curious': ['我发现一块会发光的石头', '你猜我买了什么', '我今天看到一个奇怪的东西',
                '为什么会这样', '那是什么', '这个是怎么回事'],
    'neutral': ['今天天气不错', '我在吃饭', '嗯嗯', '好的', '我在呢', '随便聊聊',
                '你吃饭了吗', '我今天去了超市'],
}

_NEGATIVE = ('难过', '伤心', '委屈', '失落', '失败', '紧张', '害怕', '担心', '想哭', '不开心')
_NEGATED = ('不难过', '不伤心', '不委屈', '不失落', '不紧张', '不害怕', '不担心',
            '没有难过', '没有伤心', '没有不开心', '不会失败')


def _find_cached_model() -> str | None:
    env = os.environ.get('EASYDUCK_BGE_MODEL')
    if env and Path(env).is_dir():
        return env
    base = Path.home() / '.cache' / 'huggingface' / 'hub' / 'models--BAAI--bge-small-zh' / 'snapshots'
    for p in glob.glob(str(base / '*')):
        if (Path(p) / 'config.json').is_file():
            return p
    return None


def _make(emotion, intensity, gesture, direction, speech_intent, style, cause, intent):
    return plan.TurnPlan(
        plan.Emotion(emotion, max(0.0, min(1.0, intensity))),
        plan.Speech(speech_intent, style),
        plan.Gesture(gesture, direction, 'speech_start' if gesture != 'none' else 'none'),
        intent, False, cause,
    )


class SemanticPlanner:
    def __init__(self, model_path: str | None = None):
        from sentence_transformers import SentenceTransformer
        path = model_path or _find_cached_model()
        if not path:
            raise RuntimeError('bge-small-zh cache not found')
        self.model = SentenceTransformer(path, device='cpu', local_files_only=True)
        self.vectors = {}
        for label, samples in LABEL_ANCHORS.items():
            self.vectors[label] = self.model.encode(samples, normalize_embeddings=True)

    def classify(self, text: str):
        phone = (text or '').strip()
        if not phone:
            raise ValueError('empty transcript')
        # Negation is the one thing a short embedding model reliably misses;
        # handle explicit "不难过/不紧张" before its positive class wins.
        if any(n in phone for n in _NEGATED) and not any(
                n in phone.replace('不开心', '') for n in _NEGATIVE if n not in phone):
            # If a negated negative is the only negative-like phrase, treat as
            # steady/positive rather than sad.
            return 'positive', 0.0, {}
        q = self.model.encode([phone], normalize_embeddings=True)[0]
        scores = {label: float((vectors @ q).max()) for label, vectors in self.vectors.items()}
        ordered = sorted(scores.items(), key=lambda kv: -kv[1])
        return ordered[0][0], ordered[0][1], dict(ordered)

    def analyze(self, text: str, prior: dict | None = None) -> plan.TurnPlan:
        label, score, _ = self.classify(text)
        prior = prior or {}
        prior_dominant = prior.get('dominant_emotion') or ''
        prior_emotions = prior.get('emotions') or {}
        prior_cause = prior.get('cause') or ''
        if label == 'trick':
            if prior_dominant in ('curious', 'happy') or '礼物' in prior_cause or '礼物' in text:
                return _make('sad', 0.62, 'shake', None,
                             '期待落空，有点委屈，想小小抱怨一下；如果对方接着哄，就慢慢缓和',
                             'gentle', '本来正等着礼物，却被告知是骗人的，有点委屈', 'tricked')
            return _make('annoyed', 0.55, 'shake', None,
                         '被逗了，有点不服气，调皮地回一句',
                         'playful', '被捉弄了，有点小脾气', 'teased')
        if label == 'comfort':
            if prior_dominant in ('sad', 'curious') or prior_emotions.get('sad', 0.0) > 0.2:
                return _make('happy', 0.62, 'tilt', 'left',
                             '被哄后开心了一些，但还记得刚才的小委屈，语气柔和',
                             'warm', '被认真哄了，气消了一些，还留着一点小委屈', 'comforted')
            return _make('happy', 0.62, 'tilt', 'left',
                         '感受到对方的善意，开心地回应', 'warm',
                         '对方在安慰/哄小鸭，心里暖暖的', 'comforted')
        if label == 'recall':
            keep = prior_dominant if prior_dominant in ('happy', 'sad', 'annoyed', 'caring', 'curious') else 'neutral'
            gesture = 'nod' if keep == 'happy' else ('tilt' if keep in ('sad', 'caring', 'curious') else 'none')
            return _make(keep, max(0.35, min(0.65, prior_emotions.get(keep, 0.45))), gesture,
                         'left' if gesture == 'tilt' else None,
                         '回想刚才真实的心情，自然回答；不假装忘记，也不夸张',
                         'gentle' if keep in ('sad', 'caring') else 'natural',
                         '在回答关于刚才互动的问题，沿用之前的真实心情', 'recall')
        mapping = {
            'greet': ('happy', 0.62, 'nod', None, '开心地打个招呼，像见到熟人一样自然', 'playful',
                      '对方来打招呼了，很开心', 'greet'),
            'praise': ('happy', 0.72, 'nod', None, '被夸得开心，有点小得意，轻松接话', 'playful',
                       '被夸了，心里美滋滋的', 'praised'),
            'positive': ('happy', 0.72, 'nod', None, '开心地接话，把好心情表现出来', 'playful',
                         '听到好消息/好心情，自己也跟着开心', 'positive'),
            'celebrate': ('proud', 0.82, 'nod', None, '替对方高兴，带点小得意地祝贺，想听更多细节',
                          'excited', '用户分享了好消息，真心为对方高兴', 'celebrate'),
            'gift': ('curious', 0.82, 'tilt', 'right', '眼睛一亮，好奇又期待，想追问是什么',
                     'excited', '听到神秘礼物或新鲜事，好奇心被勾起来', 'curious'),
            'curious': ('curious', 0.78, 'tilt', 'right', '好奇地追问，想弄明白',
                        'excited', '听到新鲜/奇怪的事，好奇心被勾起来', 'curious'),
            'tease': ('annoyed', 0.58, 'shake', None, '有点不服气，调皮地反驳，但不过分凶',
                      'playful', '被说笨/被逗了，有点不服气', 'teased'),
            'user_sad': ('caring', 0.68, 'tilt', 'left', '先安静听对方说，温和安慰，不急着讲道理',
                         'gentle', '用户说自己难过或受挫，先陪着、温和回应', 'user_sad'),
            'factual': ('neutral', 0.25, 'none', None, '直接、自然地回答问题；普通问答不需要动作',
                        'natural', '普通问答，不需要额外动作', 'answer'),
            'neutral': ('neutral', 0.2, 'none', None, '自然、轻松地回应，不需要为了显得活泼而强行做动作',
                        'natural', '普通聊天，没有明显情绪变化', 'chat'),
        }
        if label in mapping:
            return _make(*mapping[label])
        return _make('neutral', 0.2, 'none', None, '自然回应', 'natural', '普通聊天', 'chat')


def analyze(text: str, prior: dict | None = None, model_path: str | None = None) -> plan.TurnPlan:
    return SemanticPlanner(model_path).analyze(text, prior)
