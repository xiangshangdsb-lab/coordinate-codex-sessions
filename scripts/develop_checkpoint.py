"""Replay V1 collaboration batches against their original peer roots."""

import hashlib
import json
from pathlib import Path
import secrets
import time

import auto
from peer_rpc import MissingPeerAnswers, PeerRPCError


def _encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True,
                      separators=(',', ':')).encode('ascii')


def _digest(value):
    return hashlib.sha256(_encode(value)).hexdigest()


def _read(directory):
    envelope = json.loads((Path(directory) / 'dispatch.json').read_text(encoding='utf-8'))
    data = envelope.get('data') if isinstance(envelope, dict) else None
    if (not isinstance(data, dict) or envelope.get('sha256') != _digest(data)
            or data.get('version') != 1 or not isinstance(data.get('context'), dict)
            or not isinstance(data.get('batches'), list)):
        raise ValueError('Invalid dispatch checkpoint or SHA256 mismatch')
    return data


def load_context(directory):
    return _read(directory)['context']


def dispatch_status(directory, workspace, workers):
    """Summarize the last persisted batch without returning peer IDs or drafts."""
    data = _read(directory)
    context = data['context']
    if context.get('workspace') != workspace or context.get('workers') != workers:
        raise ValueError('Dispatch checkpoint does not match this run')
    if not data['batches']:
        return None
    batch = data['batches'][-1]
    if not isinstance(batch, dict):
        raise ValueError('Invalid dispatch batch')
    stage = batch.get('stage')
    if stage not in ('author', 'review'):
        return None  # An older checkpoint cannot reliably identify the assignment.
    field = 'reviewer_thread_id' if stage == 'review' else 'thread_id'
    roots = {row[field]: row['task'] for row in workers}
    active = set(batch['markers'])
    answers, failed = batch['answers'], batch['failed']
    if (not active <= roots.keys() or not isinstance(answers, dict) or not isinstance(failed, dict)
            or not answers.keys() <= active or not failed.keys() <= active):
        raise ValueError('Invalid dispatch participants')
    summary = {'stage': stage, 'total': len(active),
               'received': sum(bool(text) for text in answers.values()),
               'waiting_for': [task for root, task in roots.items()
                               if root in active and root not in answers and root not in failed]}
    if failed:
        summary['failed'] = len(failed)
    if len(answers) > summary['received']:
        summary['empty'] = len(answers) - summary['received']
    return summary


def _marker():
    return '[codex-team dispatch ' + secrets.token_hex(24) + ']'


class Checkpoint:
    def __init__(self, directory, context, *, resume=False):
        self.path = Path(directory) / 'dispatch.json'
        self.index = 0
        self.resume = resume
        if not isinstance(context, dict):
            raise ValueError('Dispatch context must be an object')
        if resume:
            self.data = _read(directory)
            if _encode(self.data['context']) != _encode(context):
                raise ValueError('Dispatch context changed since the original run')
        else:
            if self.path.exists():
                raise ValueError('Dispatch checkpoint already exists')
            self.data = {'version': 1, 'context': json.loads(_encode(context)), 'batches': []}
            self._save()

    @property
    def has_recorded_batch(self):
        return self.index < len(self.data['batches'])

    def _save(self):
        auto.write_json(self.path, {'sha256': _digest(self.data), 'data': self.data},
                        ensure_ascii=True)

    def run(self, rpc, prompts, timeout, schema, *, stage=None):
        deadline = time.monotonic() + timeout
        batches = self.data['batches']
        number = self.index
        self.index += 1
        signature = _digest([number, prompts, schema])
        events = getattr(rpc, 'supports_dispatch_events', False) is True
        replay = number < len(batches)
        if replay:
            batch = batches[number]
            if (not self.resume or not isinstance(batch, dict)
                    or batch.get('signature') != signature
                    or set(batch['markers']) != set(prompts)):
                raise ValueError('Dispatch replay mismatch at batch %d' % number)
        else:
            if number != len(batches):
                raise ValueError('Dispatch batch sequence is incomplete')
            batch = {'signature': signature, 'markers': {root: [_marker()] for root in prompts},
                     'sent': {} if events else dict.fromkeys(prompts),
                     'answers': {}, 'failed': {}, 'errors': []}
            if stage is not None:
                batch['stage'] = stage
            batches.append(batch)
            self._save()

        # A null answer means the turn finished without a final response. It
        # belongs to the driver's correction loop, never to transport retry.
        answers = batch['answers']
        failed = batch['failed']
        markers = batch['markers']
        sent = batch['sent']

        def dispatch_event(root, stage, value):
            # Absence means no write has been attempted. Null is the ambiguous
            # send/ack window and always requires a marker lookup.
            if stage == 'verified':
                answers[root] = value
            else:
                sent[root] = value if stage == 'started' else None
            self._save()

        def replies():
            return {root: answers[root] for root in prompts if answers.get(root) is not None}

        def remaining():
            left = deadline - time.monotonic()
            if left <= 0:
                raise PeerRPCError('Dispatch time budget exhausted', completed_replies=replies())
            return left

        def record_error(exc):
            # Interruptions still fail the current invocation. A later explicit
            # resume must confirm the original marker and turn before resending.
            failed.update((root, reason) for root, reason in exc.failed_turns.items()
                          if root not in exc.interrupted_turns)
            for root in exc.unverified_replies:
                failed.setdefault(root, 'Peer permissions were not verified')
            batch['errors'].append(str(exc))
            self._save()
            exc.completed_replies.update(replies())

        if failed:
            raise PeerRPCError('Dispatch has failed turns: ' + str(failed),
                               completed_replies=replies(), failed_turns=dict(failed))

        pending = [root for root in prompts if root not in answers]
        if replay and pending:
            retry = []
            blocked = []
            for root in pending:
                if root not in sent:
                    continue
                try:
                    turn = rpc.find_turn(root, markers[root][-1], timeout=remaining())
                except PeerRPCError as exc:
                    record_error(exc)
                    raise
                status = turn.get('status') if isinstance(turn, dict) else None
                if sent[root] and (not isinstance(turn, dict) or turn.get('turn_id') != sent[root]):
                    blocked.append(root + ' historical turn ID mismatch')
                    continue
                if status == 'completed':
                    output = turn.get('output', '')
                    if not isinstance(output, str):
                        raise PeerRPCError('Invalid persisted peer output for ' + root,
                                           completed_replies=replies())
                    answers[root] = output if output.strip() else None
                    self._save()
                elif status == 'failed':
                    failed[root] = turn.get('error') or 'Persisted peer turn failed'
                    self._save()
                elif (status == 'interrupted' or
                      (status == 'inProgress' and turn.get('live') is False)):
                    if len(markers[root]) == 1:
                        retry.append(root)
                    else:
                        blocked.append(root + ' already retried')
                else:
                    blocked.append('%s status=%s, inactive turn not confirmed' % (root, status))
            if failed or blocked:
                message = 'Cannot resume dispatch: ' + ', '.join(
                    blocked + ['%s %s' % item for item in failed.items()])
                batch['errors'].append(message)
                self._save()
                raise PeerRPCError(message, completed_replies=replies(), failed_turns=dict(failed))
            pending = [root for root in pending if root in retry or root not in sent]
            if pending:
                remaining()
                for root in retry:
                    markers[root].append(_marker())
                    sent.pop(root)
                if not events:
                    sent.update(dict.fromkeys(pending))
                self._save()

        if pending:
            outgoing = {root: markers[root][-1] + '\n' + prompts[root] for root in pending}
            try:
                if events:
                    rpc.dispatch_event = dispatch_event
                try:
                    result = rpc.run_turns(outgoing, remaining(), schema)
                finally:
                    if events:
                        rpc.dispatch_event = None
            except MissingPeerAnswers as exc:
                for root in pending:
                    answers[root] = exc.replies.get(root)
                batch['errors'].append(str(exc))
                self._save()
                raise MissingPeerAnswers(str(exc), replies()) from exc
            except PeerRPCError as exc:
                for root in pending:
                    if root in exc.completed_replies:
                        answers[root] = exc.completed_replies[root]
                record_error(exc)
                raise
            # A normal return is a finished batch. Older transports omit
            # completed peers without a final instead of raising MissingPeerAnswers.
            # Verified events may have already persisted every final answer.
            completed = {root: result.get(root) for root in pending}
            if any(root not in answers or answers[root] != value for root, value in completed.items()):
                answers.update(completed)
                self._save()

        result = replies()
        if len(result) != len(prompts):
            missing = [root for root in prompts if root not in result]
            raise MissingPeerAnswers('Peer turns produced no final answer: ' + ', '.join(missing), result)
        return result
