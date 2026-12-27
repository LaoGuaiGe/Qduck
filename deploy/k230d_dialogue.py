"""Per-call SHIP7 session, loaded privately while the TLS handshake runs."""
from collections import deque
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import re
import select
import socket
import struct
import subprocess
import threading
import time

from deploy import moss_live as wire
from deploy.emotion.personality import load_persona, render_persona
from deploy.k230d_demand import private
from deploy.k230d_live import (AUDIO, AV_REPORT, VIDEO, DEFAULT_SETTINGS, STYLES,
                               TURN_PRESETS, LiveError, helper, valid_settings,
                               _RESULT_QUERY, _REPEAT, _SHAKE_AGAIN, _HEAD_REQUEST,
                               _COMMAND_PREFIX, _LOCK, _UNLOCK, _CANCEL, _MENTION,
                               _RULE_ATTEMPT)
from deploy.k230d_trace import trace

Beak = private(Path(__file__).with_name('k230d_beak.py')).Beak
Agreements = private(Path(__file__).with_name('k230d_events.py')).Agreements
Prosody = private(Path(__file__).with_name('k230d_prosody.py')).Prosody


VOICE_RULE = ('正常聊天时自然接话，问问题就直接回答。对方要求你做动作或再做一次，只简短应声，'
              '比如“嗯”“好呀”，说完就停。动作交给身体表达，不说动作名、方向或进度，'
              '不宣称刚做完，不问对方看到了没，不编理由。内部记录不要念出来。'
              '只有对方明确追问上次结果时才参考历史记录，没证据就说没确认。')
_POSES = dict(nod='点头', shake='摇头', tilt_left='向左歪头', tilt_right='向右歪头',
              look_left='向左看', look_right='向右看')
_RESULTS = dict(verified='已完成', interrupted='中断', unknown='未确认', skipped='未执行')


def direct_pose(text):
    if not isinstance(text, str) or len(text) > 64:
        return None
    command = _COMMAND_PREFIX.sub('', re.sub(r'[，、,\s]', '', text.lower()))
    command = re.sub(r'[。！？.!?]', '', command)
    # An ASR completion marker is accepted only in a bare imperative.
    # Never reinterpret a subject's report or question as an instruction.
    if not re.search('[?？]', text):
        repeated = re.fullmatch(r'(点|摇)了(?:\1|下)(?:你的)?头', command)
        if repeated:
            return 'nod' if repeated[1] == '点' else 'shake'
    if _SHAKE_AGAIN.fullmatch(command):
        return 'shake'
    match = _HEAD_REQUEST.fullmatch(command)
    if not match:
        return None
    if match['nod']:
        return 'nod'
    if match['shake']:
        return 'shake'
    if match['tilt']:
        if '头' not in match['tilt'] and '脑袋' not in match['tilt']:
            return None
        return 'tilt_right' if match['side'] == '右' else 'tilt_left'
    side = match['look'] or match['turn'] or match['target']
    return 'look_right' if side == '右' else 'look_left'


# An explicit inhibition persists across turns. A report about a gesture
# suppresses expression in its own reply, without becoming a new command.
_INHIBIT_SCRIPT = str.maketrans('別動頭搖轉擺許暫時腦袋亂繼續', '别动头摇转摆许暂时脑袋乱继续')


def _plain(text):
    return re.sub(r'[，。！？、,.!?；;\s]', '', text.lower()) if isinstance(text, str) else ''


class HeadGuard:
    """Lives only for one call, across transparent reconnect attempts."""
    def __init__(self):
        self.locked = False
        self.last_pose = None
        self.last_at = None
        self.recent_command = None
        self.recent_speech = deque(maxlen=8)
        self.agreements = Agreements()
        self.receipt = None
        self.body = ''
        self.plan_prompt = ''
        self.notice = ''
        self.since = 0

    def refresh(self):
        # Only fixed vocabulary goes into instructions. Each snapshot replaces
        # the previous one; no transcript, trigger phrase or command history.
        rules = '禁止头部动作。' if self.locked else self.agreements.prompt()
        result = self.notice
        if self.receipt:
            _, pose, status = self.receipt
            result = '只供追问上次结果时参考的历史记录，不能用于新请求。' + _POSES[pose] + _RESULTS[status] + '。'
        self.body = ('\n' + rules + result) if rules or result else ''

    def supersede(self, since, notice):
        # A previous request can finish later. Keep its result in the local
        # trace, but never describe it as proof for this new request.
        self.since, self.notice, self.receipt = since, notice, None
        self.refresh()

    def record(self, gid, pose, status):
        if gid >= self.since and (self.receipt is None or gid > self.receipt[0]):
            self.notice = ''
            self.receipt = gid, pose, status
            self.refresh()


_EVENTS = {'input.speech.started':'speech_start', 'input.speech.stopped':'speech_stop',
           'input.transcript.done':'user', 'input.completed':'input_done',
           'response.created':'response', 'output.transcript.done':'duck',
           'response.ended':'response_end', 'response.audio.stop':'interrupt',
           'response.interrupted':'interrupt'}


def trace_message(action, data):
    # Copy only the small, final fields we use to join turns. Never log
    # request bodies, connection properties, credentials or raw media.
    kind = _EVENTS.get(action) if isinstance(action, str) else None
    if not kind:
        return
    fields = {}
    for key in ('run_id', 'turn_id', 'turn'):
        if HeadTools.identifier(data.get(key)) or type(data.get(key)) is int:
            fields['run' if key == 'run_id' else key] = data[key]
    if kind in ('user', 'duck') and isinstance(data.get('text'), str):
        fields['text'] = data['text'][:1024]
    if kind in ('input_done', 'response_end'):
        key = 'outcome' if kind == 'input_done' else 'status'
        if isinstance(data.get(key), str):
            fields[key] = data[key][:48]
    trace.emit(kind, **fields)


class HeadTools:
    """Local commands are bound to input turns. Expression is bound to speaker runs."""
    AUTO = ('nod', 'tilt_left', 'tilt_right', 'shake')
    REPEAT_SECONDS = 12
    SWAY_ONLY = ('mention', 'agreement_reject', 'agreement_set', 'agreement_change')

    def __init__(self, ws, enqueue, guard=None, planner=None):
        self.enqueue = enqueue
        self.guard = guard if guard is not None else HeadGuard()
        self.planner = planner
        self.prior_state = None
        self.pending_inputs = {}
        self.guard.plan_prompt = ''
        self.inputs = {}
        self.replies = {}
        self.epoch = 0
        self.closed = deque(maxlen=64)
        self.used = deque(maxlen=64)
        self.playing = None
        self.latest = self.resume = None
        self.job = None
        self.short = None
        self.input_count = 0
        self.repeatable = None

    @staticmethod
    def identifier(value):
        return isinstance(value, str) and 0 < len(value) <= 256

    @staticmethod
    def _event(turn, run, status, detail, reason, pose=None, **fields):
        trace.emit('gesture', status=status, detail=detail, reason=reason, pose=pose,
                   turn=turn, run=run, **fields)

    def _reply(self, run):
        if run not in self.replies:
            if len(self.replies) >= 16:
                old = next(k for k in self.replies if k != self.playing)
                self.playback_ended((old, None))
            self.replies[run] = dict(cue=None, turn=None, epoch=-1,
                                     block='unbound', started=False, spoken='',
                                     turn_id=None, heard=False, continuation=False,
                                     decided=False, sway=False, samples=0, final=False,
                                     input_count=-1, candidate=False)
        return self.replies[run]

    def _final(self, turn, text):
        valid = self.identifier(turn) or type(turn) is int
        message = _plain(text)
        release = bool(_UNLOCK.fullmatch(message) and not re.search('[?？]', text))
        inhibit = not release and _LOCK.search(message.translate(_INHIBIT_SCRIPT))
        cancel = _CANCEL.search(message.translate(_INHIBIT_SCRIPT))
        guard = self.guard
        rules = guard.agreements
        withdraw = valid and bool(message) and rules.cancel(text)
        if valid and turn in self.inputs and not (inhibit or cancel or withdraw):
            # A retransmitted ASR final cannot replay a command or unlock a later ban.
            self._event(turn, None, 'skipped', 'direct', 'duplicate_final')
            return
        now = time.monotonic()
        pose = direct_pose(text)
        prior, self.repeatable = self.repeatable, None
        if self.job:
            self.job['repeatable'] = False
        block = change = None
        detail, reason = 'direct', 'explicit'
        if inhibit:
            guard.locked = True
            block = 'inhibit'
        elif not valid or not message:
            block = 'cancel' if cancel else 'missing_input'
        elif any(now - at < 1.5 and message in said for at, said in guard.recent_speech):
            block = 'echo'
        elif withdraw:
            change = rules.apply(text)
            block = 'cancel'
        elif cancel:
            block = 'cancel'
        elif release:
            guard.locked = False
            block = 'release'
        elif guard.locked:
            block = 'locked'
        elif _REPEAT.fullmatch(message):
            # One adjacent request, only when the preceding explicit action
            # was measured. A reconnect, topic change or failed attempt clears it.
            if (prior and not self.job and not re.search('[?？]', text)
                    and 0 <= now - prior[1] <= self.REPEAT_SECONDS):
                pose, reason = prior[0], 'repeat'
            else:
                block = 'mention'
        elif not pose:
            change = rules.apply(text)
            if change:
                block = 'agreement_' + change
            else:
                pose = rules.match_user(text)
                if pose:
                    detail, reason = 'agreement', 'trigger'
                elif _MENTION.search(message):
                    block = 'mention'
        if change or block in ('release', 'inhibit'):
            guard.refresh()
            trace.emit('agreement', turn=turn, status=change or block, active=rules.active,
                       locked=guard.locked, rule=rules.prompt())
        if not block and pose:
            if (reason != 'repeat' and guard.recent_command
                    and guard.recent_command[0] == pose and now - guard.recent_command[1] < 1.6):
                block = 'duplicate_command'
            else:
                block = 'direct_priority'
                guard.recent_command = pose, now
        if block in ('agreement_reject', 'mention') and not _RESULT_QUERY.fullmatch(message):
            note = '本轮未执行新动作。'
            if change == 'reject' and _RULE_ATTEMPT.search(message):
                note += '未保存这条新约定。'
            guard.supersede(time.monotonic_ns(), note)
        elif block in ('agreement_set', 'agreement_change', 'release', 'inhibit', 'cancel') and not self.job:
            guard.supersede(time.monotonic_ns(), '')
        elif block == 'duplicate_command' or (pose and block == 'locked'):
            guard.supersede(time.monotonic_ns(), '本轮未执行新动作。')
        elif not block and guard.notice and not self.job:
            guard.supersede(time.monotonic_ns(), '')
        if change in ('set', 'change') or block in ('inhibit', 'release', 'cancel', 'direct_priority'):
            # Silence prior queued and audible runs immediately. No cloud event
            # from one of those runs can cancel the independent new command.
            self.epoch += 1
            self.resume = None
            if block != 'direct_priority' or (self.job and self.job['run'] is not None):
                self._cancel(block)
        if self.planner:
            # Explicit commands, inhibitions and conversation agreements own their turns.
            guard.plan_prompt = ''
            if valid and not block and not rules.active:
                if len(self.pending_inputs) >= 6:
                    self.pending_inputs.pop(next(iter(self.pending_inputs)))
                self.pending_inputs[turn] = text.strip()[:300]
                self._request_plan(' '.join(self.pending_inputs.values()), commit=False)
            else:
                self.pending_inputs.clear()
        if valid:
            if len(self.inputs) >= 96:
                self.inputs.pop(next(iter(self.inputs)))
            self.inputs[turn] = self.epoch, block, None if block else rules.reply(text)
        if block == 'direct_priority':
            self._event(turn, None, 'intent', detail, reason, pose)
            self._submit(turn, None, pose, detail, reason)
        elif block:
            self._event(turn, None, 'still', detail, block, pose)

    def _request_plan(self, text, *, commit):
        if not isinstance(text, str) or not text.strip():
            return
        from deploy.emotion.host_client import PlannerError
        try:
            data = self.planner.plan(text, self.prior_state, commit=commit)
        except (PlannerError, RuntimeError, OSError):
            self.guard.plan_prompt = ''
            return
        p = data.get('plan') or {}
        if not commit:
            # A preview informs the reply but cannot authorize movement.
            hint = data.get('hint')
            self.guard.plan_prompt = hint[:600] + '\n' if isinstance(hint, str) and hint else ''
            return
        pose = None
        g = p.get('gesture') if isinstance(p.get('gesture'), dict) else {}
        gtype = g.get('type')
        if gtype in ('nod', 'shake'):
            pose = gtype
        elif gtype == 'tilt' and g.get('direction') in (None, 'left', 'right'):
            pose = 'tilt_' + (g.get('direction') or 'left')
        elif gtype == 'look_side' and g.get('direction') in ('left', 'right'):
            pose = 'look_' + g['direction']
        e = p.get('emotion') if isinstance(p.get('emotion'), dict) else {}
        name, intensity = e.get('name'), e.get('intensity', 0.0)
        if isinstance(name, str) and name:
            previous = (self.prior_state or {}).get('emotions') or {}
            emotions = {key: value * 0.7 for key, value in previous.items()}
            try:
                emotions[name] = max(float(intensity), emotions.get(name, 0.0))
            except (TypeError, ValueError):
                pass
            self.prior_state = {
                'dominant_emotion': name, 'emotions': emotions,
                'cause': p.get('cause') or '',
            }
        return pose

    def capture(self):
        # Disqualify only the narrow post-playback path. Raw mic activity
        # never interrupts playback, a direct command or a normal cue.
        self.input_count += 1
        self.short = None

    def _finish_short(self, run, data):
        pair, item, end = self.short
        self.short = None
        elapsed = time.monotonic_ns() - end
        if not 0 <= elapsed <= 200_000_000:
            reason = 'expired'
        elif (pair != (run, data.get('turn_id')) or run != self.latest
              or self.epoch != item['epoch'] or self.input_count != item['input_count']):
            reason = 'superseded'
        elif self.guard.locked or self.job or item['turn'] in self.used:
            reason = 'blocked'
        else:
            choice = item['cue'].short_final(data.get('text'))
            if choice:
                self._submit(item['turn'], run, choice[0], 'agreement', 'short_final')
                return
            reason = 'ambiguous'
        self._event(item['turn'], run, 'still', 'agreement', reason, late_ms=elapsed//1_000_000)

    def receive(self, action, data):
        run, turn = data.get('run_id'), data.get('turn')
        if action in ('input.speech.started', 'input.transcript.done', 'response.created',
                      'response.audio.stop', 'response.interrupted') or (
                action == 'input.completed' and data.get('outcome') != 'response'
                or action == 'response.ended' and data.get('status') in ('failed', 'aborted')):
            self.capture()
        if self.short and action == 'output.transcript.done' and run == self.short[0][0]:
            self._finish_short(run, data)
            return
        if action == 'input.transcript.done':
            self._final(turn, data.get('text'))
            return
        if self.planner and action == 'input.completed' and data.get('outcome') == 'no_response':
            self.pending_inputs.clear()
            self.guard.plan_prompt = ''
        # VAD and no_response frequently come from the speaker itself. Neither
        # is evidence that the DAC has stopped or the operator cancelled.
        if not self.identifier(run) or run in self.closed:
            return
        if action in ('response.audio.stop', 'response.interrupted'):
            item = self.replies.get(run)
            # The next created run may continue a genuinely audible answer
            # without a second input.completed. Never inherit a full gesture.
            if (item and run == self.latest and item['heard'] and not item['block']
                    and not item['continuation'] and item['epoch'] == self.epoch
                    and not self.guard.locked and data.get('turn_id', item['turn_id']) == item['turn_id']):
                self.resume = item['turn'], item['turn_id']
            self.playback_ended((run, data.get('turn_id')))
        elif action == 'response.ended' and data.get('status') in ('failed', 'aborted'):
            self.playback_ended((run, data.get('turn_id')))
        elif action == 'response.created':
            prior, self.resume, self.latest = self.resume, None, run
            item = self._reply(run)
            turn_id = data.get('turn_id')
            if self.identifier(turn_id):
                if item['turn_id'] is not None and item['turn_id'] != turn_id:
                    item['block'] = 'wrong_turn'
                    return
                item['turn_id'] = turn_id
                if (prior and prior[1] == turn_id and not self.guard.locked
                        and item['block'] == 'unbound' and not item['started']):
                    item.update(turn=prior[0], epoch=self.epoch, block=None, continuation=True)
        elif action == 'input.completed' and data.get('outcome') == 'response':
            self.latest, self.resume = run, None
            if not (self.identifier(turn) or type(turn) is int) or turn not in self.inputs:
                return
            item = self._reply(run)
            if not item['started'] and item['turn'] is None:
                item['turn'] = turn
                item['epoch'], item['block'], item['cue'] = self.inputs[turn]
                item['input_count'] = self.input_count
                if (self.planner and turn in self.pending_inputs and not item['block']
                        and item['epoch'] == self.epoch and not self.guard.locked):
                    text = ' '.join(self.pending_inputs.values())
                    self.pending_inputs.clear()
                    item['planned_pose'] = self._request_plan(text, commit=True)
                # Consume the binding, even if playback never starts.
                self.inputs[turn] = item['epoch'], 'already_bound', None
        elif action in ('output.transcript.updated', 'output.transcript.done'):
            text = data.get('text')
            if isinstance(text, str) and text:
                item = self._reply(run)
                if item['cue'] is not None:
                    turn_id = data.get('turn_id')
                    if self.identifier(turn_id) and item['turn_id'] is None:
                        item['turn_id'] = turn_id
                    if turn_id is not None and turn_id != item['turn_id']:
                        item['block'] = 'wrong_turn'
                    else:
                        item['cue'].update(text)
                        item['final'] |= action == 'output.transcript.done'
                        if not item['candidate']:
                            pending = getattr(item['cue'], '_pending', None)
                            if pending:
                                item['candidate'] = True
                                trace.emit('candidate', run=run, turn=item['turn'], pose=pending[0],
                                           reason=pending[1], final=item['final'], chars=len(text),
                                           heard=item['heard'])
                item['spoken'] = _plain(text[-128:])
                if item['started']:
                    self.guard.recent_speech.append((time.monotonic(), item['spoken']))

    def audio_start(self, run):
        # The speaker was submitted first. Actual cue selection waits for a
        # played frame. This hook never dispatches an action.
        if run not in self.closed:
            item = self._reply(run)
            item['started'] = True
            if item['spoken']:
                self.guard.recent_speech.append((time.monotonic(), item['spoken']))

    def heard(self, pair):
        item = self.replies.get(pair[0])
        if item and item['started'] and self.identifier(pair[1]):
            if item['turn_id'] is None:
                item['turn_id'] = pair[1]
            item['heard'] = item['turn_id'] == pair[1]

    def acoustic(self, pair, angles, cue):
        run = pair[0]
        item = self.replies.get(run)
        if not item or not item['started'] or angles is None:
            return None
        if not item['heard']:
            self.heard(pair)
        if not item['heard'] or item['turn_id'] != pair[1] or run != self.latest:
            return None
        if self.playing != run:
            if self.playing is not None:
                self.playback_completed((self.playing, None))
            self.playing = run
        if (self.guard.locked or item['epoch'] != self.epoch
                or (item['block'] and item['block'] not in self.SWAY_ONLY)):
            return None
        turn = item['turn']
        if not item['block'] and not item['decided'] and not item['continuation']:
            if item.get('planned_pose'):
                item['decided'] = True
                self._submit(turn, run, item['planned_pose'], 'planner', 'committed')
            choice = None if item['decided'] else item['cue'].pick(cue)
            if choice:
                item['decided'] = True
                detail = 'agreement' if choice[1] == 'agreement' else 'semantic'
                self._submit(turn, run, choice[0], detail, choice[1])
        if self.job:
            return None
        if not item['sway']:
            item['sway'] = True
            trace.emit('sway', turn=turn, run=run,
                       reason='continuation' if item['continuation'] else 'played')
        return angles

    def _submit(self, turn, run, pose, detail, reason):
        now = time.monotonic_ns()
        auto = detail == 'semantic'
        guard = self.guard
        cause = None
        if guard.locked:
            cause = 'locked'
        elif pose not in _POSES or (auto and pose not in self.AUTO):
            cause = 'invalid_pose'
        elif turn in self.used:
            cause = 'already_tried'
        elif self.job:
            cause = 'busy'
        elif auto and guard.last_at is not None:
            same = pose.split('_')[0] == guard.last_pose.split('_')[0]
            if now - guard.last_at < (10 if same else 4) * 1_000_000_000:
                cause = 'repeat' if same else 'cooldown'
        if cause:
            self._event(turn, run, 'skipped', detail, reason, pose, cause=cause)
            if cause == 'busy' and not auto:
                guard.record(now, pose, 'skipped')
            return
        self.used.append(turn)
        self.repeatable = None
        if detail == 'direct' or guard.receipt or guard.notice:
            guard.supersede(now, '本轮动作结果未确认，只需简短应声。')
        future = self.enqueue(now, pose)
        self._event(turn, run, 'requested', detail, reason, pose, gid=now)
        if future is None:
            self._event(turn, run, 'skipped', detail, reason, pose, gid=now, cause='controller_unavailable')
            guard.record(now, pose, 'skipped')
            return
        self.job = dict(gid=now, turn=turn, run=run, pose=pose, detail=detail,
                        reason=reason, future=future, started=False,
                        repeatable=detail == 'direct' and reason == 'explicit')

    def _report(self, status, cause=None):
        job = self.job
        if status in _RESULTS:
            self.guard.record(job['gid'], job['pose'], status)
        trace.emit('gesture', gid=job['gid'], turn=job['turn'], run=job['run'],
                   pose=job['pose'], detail=job['detail'], reason=job['reason'],
                   status=status, cause=cause)

    def _cancel(self, cause):
        if self.job:
            outcome = getattr(self.job['future'], 'outcome', None)
            if not self.job['started'] and outcome == 'verified':
                outcome = None
            self._report(outcome if outcome in ('verified', 'interrupted', 'unknown')
                         else 'interrupted', cause)
            self.enqueue(self.job['gid'])
            self.job = None

    def tick(self):
        job = self.job
        if not job:
            return
        elapsed = time.monotonic_ns() - job['gid']
        future = job['future']
        if not job['started']:
            expired = elapsed >= 175_000_000
            if not expired and not future.done():
                return
            try:
                started = not expired and not future.cancelled() and future.result() is True
                failure = None
            except Exception:
                started, failure = False, 'controller_error'
            if not started:
                self._report('unknown' if expired or failure else 'skipped',
                             'ack_timeout' if expired else failure or getattr(future, 'start_detail', 'rejected'))
                self.enqueue(job['gid'])
                self.job = None
                return
            job['started'] = True
            self.guard.last_at, self.guard.last_pose = job['gid'], job['pose']
            self._report('started')
        outcome = getattr(future, 'outcome', None)
        duration_ms = {'nod':940, 'shake':2080}.get(job['pose'], 3100)
        if outcome in ('verified', 'interrupted', 'unknown'):
            self._report(outcome)
            if outcome == 'verified' and job['repeatable']:
                self.repeatable = job['pose'], time.monotonic()
            self.job = None
        elif elapsed >= (duration_ms + 240) * 1_000_000:
            self._report('unknown', 'feedback_timeout')
            self.job = None

    def playback_completed(self, pair):
        self.playback_ended(pair, interrupted=False)

    def playback_ended(self, pair, interrupted=True):
        run = pair[0]
        if run in self.closed:
            return
        self.closed.append(run)
        if run == self.playing:
            self.playing = None
        if self.job and self.job['run'] == run and (interrupted or not self.job['started']):
            self._cancel('interrupted' if interrupted else 'ended_before_ack')
        item = self.replies.pop(run, None)
        if item and not item['decided']:
            if (not interrupted and run == self.latest and item['heard'] and item['turn_id'] == pair[1]
                    and not item['block'] and item['epoch'] == self.epoch and not item['continuation']
                    and not item['final'] and 0 < item['samples'] <= 16000
                    and item['input_count'] == self.input_count and not self.job and not self.guard.locked
                    and hasattr(item['cue'], 'short_final')):
                self.short = pair, item, time.monotonic_ns()
                trace.emit('short_window', turn=item['turn'], run=run, samples=item['samples'])
                return
            reason = item['block'] or ('superseded' if item['epoch'] != self.epoch
                     else 'interrupted' if interrupted else 'continuation' if item['continuation'] else 'no_event')
            self._event(item['turn'], run, 'still', 'semantic', reason, sway=item['sway'])

    def close(self):
        self.short = None
        self.repeatable = None
        self._cancel('session_closed')
        self.playing = self.latest = self.resume = None
        self.replies.clear()
        self.inputs.clear()


class SessionSettings:
    """Apply one settings update at a time from the session loop."""
    def __init__(self, ws, desired, publish, persona=None, guard=None):
        self.ws, self.desired, self.publish = ws, desired, publish
        self.guard = guard
        self.applied_body = ('', None)
        self.failed_body = None
        self.sent_since = 0
        self.late = False
        self.persona = persona or load_persona()
        self.profile = None
        self.profile_style = None
        self.profile_persona = None
        self.applied = dict.fromkeys(DEFAULT_SETTINGS)
        self.pending = None
        self.failed = None
        self.timed_out = False
        self.last_report = None

    def report(self):
        error = 'settings' if self.timed_out or self.failed == self.desired() else ''
        report = dict(settings_applied=dict(self.applied), settings_error=error)
        if report != self.last_report:
            self.last_report = report
            self.publish(**report)

    def _trace(self, status):
        _, _, (_, receipt), _ = self.pending
        gid, pose, result = receipt or (None, None, None)
        trace.emit('head_context', status=status, gid=gid, pose=pose, result=result)

    def reply(self, action, data):
        if action not in ('session.updated', 'error'):
            return False
        if self.pending is None:
            return self.timed_out and action == 'session.updated'
        sent, _, body, body_only = self.pending
        ok = action == 'session.updated' and data.get('error') == ''
        if body != self.applied_body:
            self._trace('acknowledged' if ok else 'rejected')
        if ok:
            self.applied_body = body
            self.failed_body = None
            if not body_only:
                self.applied = sent
                self.failed = None
        elif body_only:
            self.failed_body = body, self.sent_since
        else:
            self.failed = sent
        self.pending = None
        self.late = False
        self.report()
        return True

    def tick(self, now, starting):
        wanted = self.desired()
        if self.pending:
            if now < self.pending[1]:
                return False
            # Do not let an uncorrelated late acknowledgement confirm a newer update.
            # Keep a missing context ack in its own slot. No media processing
            # depends on this slot. A late reply frees it for the latest state.
            if self.pending[3]:
                if not self.late:
                    self._trace('timeout')
                    self.late = True
                return False
            self.pending = None
            self.timed_out = True
            self.report()
        if self.timed_out or wanted == self.failed:
            if starting:
                raise LiveError('settings')
            return False
        body = (self.guard.plan_prompt + self.guard.body, self.guard.receipt) if self.guard else ('', None)
        since = self.guard.since if self.guard else 0
        body_only = wanted == self.applied
        if body_only:
            self.report()
            # A rejected update suppresses retries only for that request.
            # A new request with the same wording may need to clear stale success.
            if body == self.applied_body or (body, since) == self.failed_body:
                return True
            if getattr(self.ws, 'pending', 0) and isinstance(self.ws.pending, int):
                return True
        if self.profile_style != wanted['style'] or self.profile_persona != self.persona:
            self.profile_style = wanted['style']
            self.profile_persona = self.persona
            self.profile = STYLES[self.profile_style] + render_persona(self.persona) + VOICE_RULE
        config = {'instructions': self.profile + body[0]}
        if wanted['turn'] != self.applied['turn']:
            config['scenario'] = {'preset': wanted['turn']}
        self.ws.event('session.update', session=config)
        self.sent_since = since
        self.pending = dict(wanted), now + 5, body, body_only
        if body != self.applied_body:
            self._trace('sent')
        self.report()
        return False


def ids(data):
    pair = data.get('run_id'), data.get('turn_id')
    if not all(isinstance(i, str) and 0 < len(i) <= 256 for i in pair):
        raise LiveError('protocol')
    return pair


def energy(pcm):
    # Mono signed PCM16, before the speaker mixer. Both K230D and ALSA are LE.
    return sum(x*x for x in memoryview(pcm).cast('h'))


class ReplyTiming:
    """Passive, per-call timings. Keep identification inside the call only."""
    def __init__(self, motion, report):
        self.motion, self.report = motion, report
        self.first = {}
        self.last_tick = self.last_voice = self.sent = self.sample_at = None
        self.stopped_at = self.transcript_at = self.created_at = None
        self.turn = self.reply_run = self.created_run = None
        self.policy = self.origin = self.missed = None
        self.changed = self.spans = self.gap = self.pending = 0
        self.active_frames = self.idle_frames = 0
        self.hz = None
        self.reply_index = 0

    def sample(self, now):
        self.sample_at = now
        mode, hz, missed = self.motion()
        if self.policy != mode:
            self.changed += 1
            self.policy = mode
        self.hz, self.missed = hz, missed

    def mic(self, voice, busy, pending):
        now = time.monotonic()
        if self.sample_at is None or now-self.sample_at >= .1:
            self.sample(now)
        if self.last_tick is not None:
            self.gap = max(self.gap, now-self.last_tick)
        self.last_tick = now
        self.pending = max(self.pending, pending)
        if not busy:
            self.idle_frames += 1
            self.active_frames += int(voice)
        # Use the last energetic microphone frame, not the nod suppression
        # timer. Overlapping speech/echo must not be paired to a later reply.
        if voice and not busy:
            if self.last_voice is None or now-self.last_voice > .8:
                self.spans += 1
            if self.origin is None:
                self.origin = (self.policy, self.changed, self.missed)
            self.last_voice, self.sent = now, None

    def event(self, action, data):
        # The stop event has no ID. Discard it on overlap. Attribute a
        # transcript only if input.completed links its turn to this reply.
        if action in ('input.speech.started', 'input.speech.stopped'):
            self.stopped_at = time.monotonic() if action == 'input.speech.stopped' else None
            self.turn = self.transcript_at = self.reply_run = None
        elif action == 'input.transcript.done':
            self.turn, self.transcript_at = data.get('turn'), time.monotonic()
            self.reply_run = None
        elif action == 'input.completed' and self.turn is not None and data.get('turn') == self.turn:
            self.reply_run = data.get('run_id') if data.get('outcome') == 'response' else None
        elif action == 'response.created':
            self.created_run, self.created_at = data.get('run_id'), time.monotonic()

    def flushed_socket(self, encoder, pending):
        if self.last_voice is not None and self.sent is None and not pending and not (
                encoder is not None and encoder.prev):
            self.sent = time.monotonic()

    def received(self, pair, queued, sock):
        if pair in self.first:
            return
        now = time.monotonic()
        if len(self.first) >= 32:
            self.first.pop(next(iter(self.first)))
        try:
            # Linux tcp_info.tcpi_rtt, smoothed round trip in microseconds.
            rtt = round(struct.unpack_from('=I', sock.getsockopt(
                socket.IPPROTO_TCP, socket.TCP_INFO, 104), 68)[0]/1000)
        except (OSError, AttributeError, TypeError, struct.error):
            rtt = None
        linked = pair[0] == self.reply_run
        events = (self.stopped_at if linked else None, self.transcript_at if linked else None,
                  self.created_at if pair[0] == self.created_run else None)
        self.first[pair] = (now, self.last_voice, self.sent, self.origin,
                            self.spans, round(queued/16), rtt, self.active_frames, self.idle_frames, events)
        if linked:
            self.stopped_at = self.transcript_at = self.turn = self.reply_run = None
        if pair[0] == self.created_run:
            self.created_at = self.created_run = None
        self.active_frames = self.idle_frames = 0
        self.last_voice = self.sent = self.origin = None
        self.spans = 0

    def audible(self, pair):
        start = self.first.pop(pair, None)
        if not start:
            return
        now = time.monotonic()
        self.sample(now)
        rx, voice, sent, origin, spans, queued, rtt, active, idle, events = start
        mode, changed, misses = origin or (None, None, None)
        # Continuous noise can look louder than the last syllable. Never
        # substitute that later time for a turn already closed by the service.
        valid = (spans == 1 and sent is not None and voice <= sent <= rx
                 and active >= 3 and rx-voice >= .08 and now-voice < 15
                 and all(t is None or voice <= t for t in events))
        stable = mode == self.policy and self.changed == changed
        stop, transcript, response = (round((t-voice)*1000) if valid and t is not None
                                     and voice <= t <= rx else None for t in events)
        self.reply_index += 1
        info = dict(reply_index=self.reply_index, mode=self.policy, same_mode=stable, hz=self.hz,
            missed=(self.missed-misses if stable and self.missed is not None
                    and misses is not None else None),
            voice_spans=spans, voiced_ms=active*20, listening_ms=idle*20,
            queued_ms=queued, rtt_ms=rtt,
            mic_gap_ms=round(self.gap*1000), pending_bytes=self.pending,
            send_ms=round((sent-voice)*1000) if valid else None,
            stop_ms=stop, transcript_ms=transcript, response_ms=response,
            stop_to_audio_ms=round((rx-events[0])*1000) if events[0] is not None else None,
            create_to_audio_ms=round((rx-events[2])*1000) if events[2] is not None else None,
            wait_ms=round((rx-sent)*1000) if valid else None,
            play_ms=round((now-rx)*1000),
            total_ms=round((now-voice)*1000) if valid else None)
        self.report(info)
        trace.emit('timing', run=pair[0], turn_id=pair[1], **info)
        self.gap = self.pending = 0


class Player:
    """Map the DAC's sample counter back to server chunks, including interruptions."""
    def __init__(self, ws, audio, speech=None, playback_ended=None, playback_completed=None):
        self.ws, self.audio = ws, audio
        self.timing = None
        self.speech = speech
        self.playback_ended = playback_ended
        self.playback_completed = playback_completed or playback_ended
        self.duck_playing = False
        self.user_speaking = False
        self.beak = Beak()
        self.mouth = 0.0
        self.current = None
        self.heard = deque(maxlen=32)
        self.context = self.flushing = None
        self.stopped = deque(maxlen=32)
        self.queue = deque()
        self.unsent = deque()
        self.audio_start = self.on_acoustic = self.on_heard = None
        self.audio_gain = None
        self.started_runs = deque(maxlen=32)
        self.prosody = None
        self.noted_rx = deque(maxlen=32)
        self.noted_tx = deque(maxlen=32)
        self.sent_samples = 0
        self.prime_ready = False
        self.end = self.played = 0

    def notify(self, action, pair, **args):
        self.ws.event('playback.' + action, run_id=pair[0], turn_id=pair[1], **args)
        if action in ('completed', 'stopped'):
            trace.emit('audio_end', run=pair[0], turn_id=pair[1], status=action,
                       played=self.played)
        if action == 'completed' and self.playback_completed:
            self.playback_completed(pair)
        elif action == 'stopped' and self.playback_ended:
            self.playback_ended(pair)

    def text(self, action, data):
        pair = ids(data)
        if action == 'response.audio.context':
            if self.context is not None or not isinstance(data.get('chunk_id'), str):
                raise LiveError('protocol')
            self.context = pair, data['chunk_id']
        elif pair in self.stopped:
            return
        elif action == 'response.audio.done':
            if len(self.queue) >= 512:
                raise LiveError('backlog')
            self.queue.append((pair, None, self.end, self.end, None))
            self.ack(self.played)
        elif action in ('response.audio.stop', 'response.interrupted'):
            self.stopped.append(pair)
            if not any(c[0] == pair for c in self.queue):
                if action == 'response.audio.stop':
                    self.notify('stopped', pair, played_audio_ms=0)
                elif self.playback_ended:
                    self.playback_ended(pair)
                return
            if self.flushing:
                raise LiveError('protocol')
            # Cut the DAC first. Preserve later queued replies from other runs.
            self.flushing = pair
            self.audio.send(b'X')
            if self.prosody:
                self.prosody.clear()

    def pcm(self, body):
        if self.context is None or len(body) % 2:
            raise LiveError('protocol')
        pair, name = self.context
        self.context = None
        if pair in self.stopped:
            return
        if self.end - self.played + len(body)//2 > 16*16000 or len(self.queue) >= 512:
            raise LiveError('backlog')
        if self.timing and body and pair not in self.heard:
            self.timing.received(pair, self.end-self.played, self.ws.sock)
        if body and pair not in self.noted_rx:
            self.noted_rx.append(pair)
            trace.emit('audio_rx', run=pair[0], turn_id=pair[1],
                       queued_ms=round((self.end-self.played)/16))
        self.append(pair, name, body)

    def interrupt(self):
        if self.flushing:
            return
        pair = self.current or (self.queue[0][0] if self.queue else None)
        if pair is None and self.context:
            pair = self.context[0]
        if pair:
            self.text('response.audio.stop', {'run_id': pair[0], 'turn_id': pair[1]})
        self.quiet()
        self.ack(self.played)

    def append(self, pair, name, body):
        # Keep the unmixed PCM. Scanning a whole burst here would delay both
        # the first play packet and the next microphone frame.
        start = self.end
        if body:
            if start == self.played and not self.unsent:
                self.prime_ready = len(body) >= 640
            self.unsent.append((pair, memoryview(body)))
            self.end += len(body)//2
        self.queue.append((pair, name, start, self.end, body))

    def quiet(self):
        self.duck_playing = False
        self.current = None
        self.beak.reset()
        self.mouth = 0.0
        if self.prosody and self.played >= self.sent_samples:
            self.prosody.clear()
        if self.speech:
            self.speech(0.0)

    def animate(self, played):
        # Only samples actually heard since the last DAC report, at most 20 ms.
        # Partial windows and packet boundaries must not borrow future audio.
        pair = None
        power = count = 0
        for key, _, start, end, pcm in self.queue:
            if start >= played:
                break
            lo = max(start, self.played, played - 320) - start
            hi = min(end, played) - start
            if lo >= hi:
                continue
            if pair != key:
                pair, power, count = key, 0, 0
            count += hi - lo
            power += energy(memoryview(pcm)[2*lo:2*hi])
        if not count:
            return
        if self.current != pair:
            self.beak.reset()
            self.current, self.mouth = pair, 0.0
        self.duck_playing = True
        rms = math.sqrt(power/count)
        target = min(.6, max(0., (rms-180)/8500))
        self.mouth = self.beak.update(rms, count)
        if target > .04 and pair not in self.heard:
            self.heard.append(pair)
            trace.emit('audible', run=pair[0], turn_id=pair[1], played=played)
            if self.timing:
                self.timing.audible(pair)
            if self.on_heard:
                self.on_heard(pair)


    def ack(self, played, *, flushed=False):
        if not self.played <= played <= self.end:
            raise LiveError('audio')
        advanced = played > self.played
        if advanced and not flushed:
            self.animate(played)
        self.played = played
        while self.queue and self.queue[0][3] <= played:
            pair, name, _, _, _ = self.queue.popleft()
            if name is not None:
                self.notify('chunk.completed', pair, chunk_id=name)
            elif pair not in self.stopped:
                self.notify('completed', pair)
        if flushed or (self.duck_playing and (not self.queue or self.queue[0][0] != self.current)):
            self.quiet()
        elif advanced:
            sway = None
            if (self.prosody and self.on_acoustic and not self.flushing and
                    self.current in self.heard and self.current not in self.stopped):
                angles, cue = self.prosody.sample(self.current, played)
                if angles is not None:
                    sway = self.on_acoustic(self.current, angles, cue)
            if self.speech:
                if sway is None:
                    self.speech(self.mouth)
                else:
                    self.speech(self.mouth, sway_deg=sway)

    def flushed(self, played):
        if not self.flushing:
            raise LiveError('audio')
        self.ack(played, flushed=True)
        pair = self.flushing
        self.flushing = None
        first = next((c for c in self.queue if c[0] == pair), None)
        partial = max(0, played - first[2]) if first else 0
        self.notify('stopped', pair, played_audio_ms=partial / 16)
        later = [c for c in self.queue if c[0] != pair]
        self.queue.clear()
        self.unsent.clear()
        self.prime_ready = False
        self.end = self.played = 0
        self.sent_samples = 0
        if self.prosody:
            self.prosody.clear()
        for p, name, start, end, pcm in later:
            if end > start:
                pcm = pcm[2*max(0, played-start):]
            self.append(p, name, pcm)
        self.ack(0)

    def prime(self):
        # The helper reads one packet per capture period. Supply the very first
        # full packet before its next read, then let DAC reports pace the rest.
        if not self.prime_ready or self.flushing or not self.unsent:
            return False
        self.send_block()
        return True

    def tick(self, played):
        if played == self.played and self.duck_playing and not self.flushing:
            self.quiet()  # The DAC consumed padding, not more reply samples.
        self.ack(played)
        if self.flushing or not self.unsent:
            return
        self.send_block()

    def send_block(self):
        self.prime_ready = False
        block = bytearray(b'P')
        starts = []
        pieces = []
        while len(block) < 641 and self.unsent:
            pair, pcm = self.unsent.popleft()
            if self.audio_start and pair[0] not in self.started_runs:
                self.started_runs.append(pair[0])
                starts.append(pair[0])
            n = min(641 - len(block), len(pcm))
            if not pieces or pieces[-1][0] != pair:
                pieces.append((pair, len(block)))
            block.extend(pcm[:n])
            if n < len(pcm):
                self.unsent.appendleft((pair, pcm[n:]))
        outgoing = b'P' + self.audio_gain(bytes(block[1:])) if self.audio_gain else block
        self.audio.send(outgoing)
        for run in starts:
            self.audio_start(run)
        # Only inspect successfully submitted audio. The speaker and the
        # direct command callback always get the packet before the observer.
        for i, (pair, pos) in enumerate(pieces):
            end = pieces[i+1][1] if i+1 < len(pieces) else len(block)
            start = self.sent_samples + (pos-1)//2
            if pair not in self.noted_tx:
                self.noted_tx.append(pair)
                trace.emit('audio_sent', run=pair[0], turn_id=pair[1], start=start)
            if self.prosody:
                self.prosody.feed(pair, start, memoryview(block)[pos:end])
        self.sent_samples += (len(block)-1)//2

    def close(self):
        self.audio_start = None
        if self.prosody:
            self.prosody.close()
            self.prosody = None
        if self.current:
            trace.emit('audio_end', run=self.current[0], turn_id=self.current[1],
                       status='session_closed', played=self.played)
        self.context = self.flushing = None
        self.user_speaking = False
        self.queue.clear()
        self.unsent.clear()
        self.prime_ready = False
        self.started_runs.clear()
        self.noted_rx.clear()
        self.noted_tx.clear()
        self.sent_samples = 0
        self.heard.clear()
        self.stopped.clear()
        self.end = self.played = 0
        self.quiet()


class Session:
    def __init__(self, ws, devices, video, publish, speech=None, settings=None, head_gesture=None, persona=None,
                 guard=None, camera_pool=None, planner=None):
        self.ws, self.devices = ws, devices
        self.camera_pool = camera_pool
        self.video, self.publish = video, publish
        self.speech = speech
        self.user_until = 0
        self.voiced_frames = 0
        self.listening = self.listen_blocked = False
        self.timing = None
        self.audio = self.camera = self.player = None
        self.h264 = wire.Camera()
        self.encoder = None
        self.spare_encoder = None
        self.clear_frames = 0
        self.warm_stack = None
        self.media_stop = None
        self.interrupt = None
        self.speaker_ready = False
        self.first_idr = None
        self.av = {} if video else None
        self.av_start = time.monotonic()
        self.attached = self.streaming = False
        self.samples = self.origin = self.frames = 0
        self.camera_stack = ExitStack()
        self.head = HeadTools(ws, head_gesture, guard, planner=planner) if head_gesture else None
        self.settings = SessionSettings(ws, settings, publish, persona=persona,
                                        guard=self.head.guard if self.head else None) if settings else None
        self.media_requested = False
        self.deadline = time.monotonic() + 12

    def message(self, msg, stack):
        if isinstance(msg, bytes):
            if not self.player:
                raise LiveError('protocol')
            if self.head and self.player.context:
                pair = self.player.context[0]
                item = self.head.replies.get(pair[0])
                if item and item['turn_id'] in (None, pair[1]):
                    item['samples'] += len(msg)//2
            self.player.pcm(msg)
            return
        action, data = msg.get('action'), msg.get('data') or {}
        if not isinstance(data, dict):
            raise LiveError('protocol')
        if self.timing:
            self.timing.event(action, data)
        trace_message(action, data)
        if self.head:
            self.head.receive(action, data)
            if action == 'input.speech.started':
                self.listen_blocked = False
            elif (action == 'input.transcript.done' or action == 'input.completed'
                  or action in ('response.audio.stop', 'response.interrupted')):
                self.stop_listening()
        if self.settings and self.settings.reply(action, data):
            return
        if action == 'error':
            raise LiveError('service')
        if action in ('session.closing', 'session.closed'):
            raise LiveError('ended')
        if action == 'session_attached' and not self.attached:
            self.attached = True
            self.deadline = time.monotonic() + 18
            if self.settings:
                self.settings.report()
            else:
                self.configure_media()
        elif (action == 'media.configured' and self.media_requested and not self.player
              and self.warm_stack is None):
            if data.get('error') and self.encoder is not None:
                self.encoder = None
                wire.configure(self.ws, self.video)
                return
            video_ok = wire.check_media(data, self.encoder)
            if data['input_audio']['format'] == 'pcm16':
                self.encoder = None
            if self.video and video_ok:
                # Save mixer controls before ISP allocation. This opens the
                # amplifier only, not the capture/playback PCM streams.
                self.prepare_speaker(stack)
                if self.media_stop is not None and self.media_stop.is_set():
                    return
                # The camera allocates contiguous ISP/VPU buffers on startup.
                # Wait for a decodable frame in the normal select loop before
                # starting ALSA's much shorter real-time capture deadline.
                stack.enter_context(self.camera_stack)
                self.warm_stack = stack
                self.av['camera_ms'] = self.elapsed_ms()
                self.camera_deadline = time.monotonic() + 3
                try:
                    source = (self.camera_pool.ai(self.av, self.h264)
                              if self.camera_pool is not None else helper(VIDEO, self.av))
                    self.camera = self.camera_stack.enter_context(source)
                    self.av['camera_spawn_ms'] = self.elapsed_ms()
                    if self.camera_pool is not None and getattr(self.camera, 'since', 0):
                        # A mid-GOP join waits for a new IDR. Allow for a
                        # reduced frame rate without replaying preview frames.
                        self.camera_deadline = time.monotonic() + 5
                        self.av['joined_preview'] = 1
                    self.camera_tick = self.av['camera_spawn_ms']
                    self.av.update(start_packets=0, start_gap_ms=0, start_rescued=0)
                except (OSError, subprocess.SubprocessError):
                    self.no_video('memory' if self.av.get('memory_guard') else 'open')
            elif self.video:
                self.publish(warning='codec')
                self.av['fallback'] = 'codec'
                self.open_audio(stack)
            else:
                self.open_audio(stack)
        elif self.player and action in ('response.audio.context', 'response.audio.done',
                                        'response.audio.stop', 'response.interrupted'):
            self.player.text(action, data)

    def elapsed_ms(self):
        return round((time.monotonic() - self.av_start) * 1000)

    def prepare_speaker(self, stack):
        if self.speaker_ready:
            return
        if self.av is not None:
            self.av['speaker_ms'] = self.elapsed_ms()
        try:
            stack.enter_context(self.devices.live_speaker())
        except (OSError, subprocess.SubprocessError):
            raise LiveError('audio') from None
        self.speaker_ready = True
        if self.av is not None:
            self.av['speaker_ready_ms'] = self.elapsed_ms()

    def open_audio(self, stack):
        if self.video and self.camera is None:
            cancel = getattr(self.camera_pool, 'cancel_warm', None)
            if cancel is not None:
                cancel()
        self.warm_stack = None
        if self.media_stop is not None and self.media_stop.is_set():
            return
        self.prepare_speaker(stack)
        if self.media_stop is not None and self.media_stop.is_set():
            return
        if self.av is not None:
            self.av['audio_ms'] = self.elapsed_ms()
        try:
            self.audio = stack.enter_context(helper(AUDIO, self.av) if self.video else helper(AUDIO))
        except (OSError, subprocess.SubprocessError):
            raise LiveError('audio') from None
        if self.av is not None:
            self.av['audio_spawn_ms'] = self.elapsed_ms()
        self.player = Player(self.ws, self.audio, self.speech,
                             self.head.playback_ended if self.head else None,
                             self.head.playback_completed if self.head else None)
        self.player.audio_gain = getattr(self.devices, 'scale_playback', None)
        if self.head:
            self.player.audio_start = self.start_reply
            self.player.on_heard = self.head.heard
            self.player.on_acoustic = self.head.acoustic
        self.player.timing = self.timing
        if self.speech:
            self.player.prosody = Prosody()
        if self.av is not None:
            self.av['player_ms'] = self.elapsed_ms()
        self.deadline = time.monotonic() + 3

    def start_reply(self, run):
        self.stop_listening()
        self.head.audio_start(run)

    def stop_listening(self):
        self.voiced_frames = 0
        self.listen_blocked = True
        if self.listening:
            self.listening = False
            if not self.player.duck_playing:
                self.speech(0.0)

    def listen(self, voice):
        if not self.head or not self.speech:
            return
        if voice:
            self.head.capture()
        p = self.player
        if (p.duck_playing or p.flushing or p.end != p.played or p.context or
                self.head.guard.locked or self.head.job):
            self.stop_listening()
            return
        if not p.user_speaking:
            self.stop_listening()
            self.listen_blocked = False
        if self.listen_blocked:
            return
        # Same eight 20ms voiced frames and 40ms refresh used by B+.
        # Never renew past silence, interruption or the first play packet.
        self.voiced_frames = min(10, self.voiced_frames + 1) if voice else max(0, self.voiced_frames - 2)
        if voice and self.voiced_frames >= 8 and self.samples % 640 == 0:
            self.listening = True
            self.speech(0.0, listening=True)

    def configure_media(self):
        self.media_requested = True
        self.deadline = time.monotonic() + 5
        # Voice-only sends each 20 ms PCM frame immediately. Keep video
        # compressed and prepare the same encoder for a slow voice uplink.
        if self.video:
            self.encoder = wire.input_encoder()
        else:
            self.spare_encoder = wire.input_encoder()
        wire.configure(self.ws, self.video, self.encoder)

    def microphone(self):
        packet = self.audio.recv(650)
        if len(packet) == 9 and packet[:1] == b'X':
            self.stop_listening()
            self.player.flushed(int.from_bytes(packet[1:], 'little'))
            return
        if len(packet) != 649 or packet[:1] != b'M':
            if self.av is not None:
                self.av['audio_packet_bytes'] = len(packet)
            raise LiveError('audio')
        self.deadline = time.monotonic() + 1
        # Echo-cancelled input activity is independent of output playback.
        # Uplink encoding uses the activity estimate. The service still owns barge-in.
        pcm = packet[9:] if self.samples >= 960 else bytes(640)
        voice = energy(pcm) > 320 * 400**2
        if self.timing:
            self.timing.mic(voice, self.player.duck_playing or self.player.end > self.player.played,
                            self.ws.pending)
        if voice:
            self.user_until = self.samples + 8*320
        self.player.user_speaking = self.samples < self.user_until
        self.listen(voice)
        # MOSS recognizes PCM and MLD1 per message. Fall back when two
        # frames are queued. After two clear seconds, resume PCM during
        # silence, only after the last Opus pair has been sent.
        if self.spare_encoder is not None and self.ws.pending >= 2 * 640:
            self.encoder, self.spare_encoder = self.spare_encoder, None
            self.clear_frames = 0
        elif not self.video and self.encoder is not None:
            self.clear_frames = 0 if self.ws.pending else self.clear_frames + 1
            if (self.clear_frames >= 100 and not self.player.user_speaking
                    and self.encoder.prev is None):
                self.spare_encoder, self.encoder = self.encoder, None
        self.player.tick(int.from_bytes(packet[1:9], 'little'))
        if not self.origin:
            self.origin = time.monotonic_ns() - 20_000_000
            if self.av is not None:
                self.av['mic_ms'] = self.elapsed_ms()
            self.devices.live_gain()
            if self.av is not None:
                self.av['gain_ms'] = self.elapsed_ms()
                # Mixer setup is synchronous. Allow the next select to read
                # capture packets already waiting when the mixer returns.
                self.deadline = time.monotonic() + 1
            if not self.video:
                self.ws.event('mic_state', enabled=True)
            self.publish(state='audio')
        # Silence the ADC's startup transient, keep the sample clock continuous.
        payload = self.encoder.push(pcm) if self.encoder is not None else pcm
        self.samples += 320
        if payload is None:
            return
        self.ws.queue(2, (b'\x00' if self.video else b'') + payload)
        if self.first_idr is not None:
            first, self.first_idr = self.first_idr, None
            self.send_picture(first)

    def no_video(self, reason='camera'):
        if self.streaming:
            self.ws.event('video.state', source='camera', enabled=False)
        self.first_idr = None
        self.camera = None
        self.streaming = False
        self.camera_stack.close()
        self.publish(state='audio' if self.samples else 'connecting', warning='camera')
        if self.av is not None:
            self.av['fallback'] = reason
        if self.warm_stack is not None:
            self.open_audio(self.warm_stack)

    def picture(self):
        try:
            data = self.camera.recv(160*1024 + 1)
        except BlockingIOError:
            return False
        except OSError:
            self.no_video('read')
            return
        if len(data) <= 8 or len(data) > 160*1024:
            self.no_video('invalid' if data else 'eof')
            return
        if self.warm_stack is not None or self.first_idr is not None:
            if self.warm_stack is not None:
                self.av['start_packets'] += 1
                if self.av['start_packets'] == 1:
                    self.av['first_packet_ms'] = self.elapsed_ms()
            # Keep draining even while ALSA starts. The camera exits when
            # its nonblocking send queue fills. Cache just the latest IDR.
            frame = self.h264.packet(data[8:], 0, False)
            if self.first_idr is not None:
                self.av['warm_packets'] = self.av.get('warm_packets', 0) + 1
            if frame is None:
                return
            if not frame[9]:  # <BQB> key flag. Never forward dependent slices after a gap.
                self.h264.synced = False
                return
            self.first_idr = frame
            if self.warm_stack is not None:
                self.av['idr_ms'] = self.elapsed_ms()
                self.open_audio(self.warm_stack)
            return
        if not self.origin:
            return
        stamp = struct.unpack_from('<Q', data)[0]
        if stamp < self.origin:
            # A blocking spawn may have left pre-capture frames in the socket.
            # Parse headers only and resume on a fresh IDR.
            self.h264.packet(data[8:], 0, True)
            return
        sent = self.samples - (320 if self.encoder is not None and self.encoder.prev else 0)
        index = min(sent, (stamp-self.origin)*16000 // 1_000_000_000)
        packet = self.h264.packet(data[8:], index, self.ws.pending > 8192)
        if packet:
            self.send_picture(packet)

    def send_picture(self, packet):
        if not self.streaming:
            if self.av is not None:
                self.av['first_frame_ms'] = self.elapsed_ms()
            self.ws.event('video.state', source='camera', enabled=True)
            self.streaming = True
        self.ws.queue(2, packet)
        self.frames += 1
        self.camera_deadline = time.monotonic() + 4
        if self.frames == 1 or self.frames % 10 == 0:
            self.publish(state='video', frames=self.frames)

    def run(self, stop):
        if self.av is None:
            return self.media_loop(stop)
        try:
            self.media_loop(stop)
        except Exception as exc:
            self.av['error'] = 'audio' if isinstance(exc, LiveError) and exc.args == ('audio',) else type(exc).__name__
            raise
        finally:
            self.warm_stack = self.first_idr = None
            # Only the most recent video attempt. No transcript, media, or key.
            try:
                self.av.update(total_ms=self.elapsed_ms(), frames=self.frames, samples=self.samples)
                fd = os.open(AV_REPORT, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, 'w') as out:
                    json.dump(self.av, out)
            except (OSError, AttributeError, ValueError, TypeError):
                pass

    def media_loop(self, stop):
        self.media_stop = stop
        ws = self.ws
        ws.event('attach_session', session_id=None)
        with ExitStack() as stack, ExitStack() as tool_cleanup:
            if self.head:
                tool_cleanup.callback(self.head.close)
            while not stop.is_set():
                now = time.monotonic()
                if self.interrupt is not None and self.interrupt.is_set():
                    self.interrupt.clear()
                    if self.player:
                        self.player.interrupt()
                    if self.head:
                        self.head._cancel('operator_interrupt')
                if self.warm_stack is None and now >= self.deadline:
                    if self.av is not None and self.audio:
                        self.av['mic_timeout_ms'] = round((now-self.deadline)*1000)
                    raise LiveError('audio' if self.audio else 'handshake')
                ws.heartbeat(now)
                for msg in ws.messages():
                    if stop.is_set():
                        return
                    self.message(msg, stack)
                if stop.is_set():
                    return
                if self.head:
                    self.head.tick()
                if self.settings and self.attached and self.settings.tick(now, not self.media_requested):
                    if not self.media_requested:
                        self.configure_media()
                if self.player and self.player.prime_ready and not stop.is_set():
                    # Process queued stop events first. If a tick is already
                    # waiting, it will supply the block without another send.
                    if not select.select([self.audio], [], [], 0)[0]:
                        self.player.prime()
                # When an IDR is buffered the camera is ready. Only the audio
                # deadline applies until the first tagged audio packet is sent.
                if self.warm_stack is not None:
                    tick = self.elapsed_ms()
                    self.av['start_gap_ms'] = max(self.av['start_gap_ms'], tick-self.camera_tick)
                    self.camera_tick = tick
                    if time.monotonic() >= self.camera_deadline:
                        # Scheduling stalls can span the entire startup window.
                        # Recover split SPS/PPS and IDR already in the nonblocking
                        # socket, without adding another wait or running unbounded.
                        self.av['start_expiry_ms'] = tick
                        for _ in range(8):
                            if stop.is_set():
                                return
                            if self.picture() is False:
                                break
                            if self.warm_stack is None:
                                self.av['start_rescued'] = int(self.first_idr is not None)
                                break
                        if stop.is_set():
                            return
                        if self.warm_stack is not None:
                            self.no_video('timeout')
                elif (self.camera and self.first_idr is None and now >= self.camera_deadline
                      and not stop.is_set()):
                    self.no_video('timeout')
                ws.flush()
                camera = self.camera
                sources = [s for s in (ws.sock, self.audio, camera) if s is not None]
                ready, _, _ = select.select(sources, [ws.sock] if ws.pending else [], [],
                                             0 if ws.sock.pending() else .08)
                if stop.is_set():
                    return
                if ws.sock in ready or ws.sock.pending():
                    ws.read()
                if stop.is_set():
                    return
                if camera is not None and camera in ready and self.first_idr is not None:
                    self.picture()
                    camera = None
                if stop.is_set():
                    return
                if self.audio in ready:
                    self.microphone()
                if camera is not None and camera in ready and not stop.is_set():
                    self.picture()
                ws.flush()
                if self.timing:
                    self.timing.flushed_socket(self.encoder, ws.pending)

    def close(self):
        self.stop_listening()
        if self.head:
            self.head.close()
        if self.player:
            self.player.close()
        # All capture handles have already been released. Never send queued
        # microphone or camera data after a local stop.
        with self.ws.sock as sock:
            if self.attached and not self.ws.pending:
                try:
                    sock.settimeout(.4)
                    sock.sendall(wire.frame(1, b'{"action":"session.close"}'))
                    end = time.monotonic() + 2
                    while time.monotonic() < end:
                        self.ws.read()
                        for m in self.ws.messages():
                            if isinstance(m, dict) and m.get('action') == 'session.closed':
                                return
                except (OSError, ValueError, LiveError):
                    pass
