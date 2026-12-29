"""Replay V1 collaboration batches against their original peer roots."""

from collections.abc import Mapping
import hashlib
import json
from pathlib import Path
import re
import secrets
import time
import weakref

import auto
from peer_rpc import MissingPeerAnswers, PeerRPCError, unbound_history_failure


def _encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True,
                      separators=(',', ':')).encode('ascii')


def _digest(value):
    return hashlib.sha256(_encode(value)).hexdigest()


_PACK_THRESHOLD = 64 * 1024
# Routing keys and ACKs are small. Split only batches with a long response,
# where re-escaping the same strings dominates the cost of encoding events.
_LARGE_ANSWER = 8192


class _PackedPrompts(Mapping):
    """Keep one UTF-8 body per recipient. Materialize marked text only on access."""

    def __init__(self, bodies, prefixes=None):
        self._bodies = bodies
        self._prefixes = prefixes

    def __iter__(self):
        return iter(self._bodies if self._prefixes is None else self._prefixes)

    def __len__(self):
        return len(self._bodies if self._prefixes is None else self._prefixes)

    def __getitem__(self, key):
        body = self._bodies[key]
        if self._prefixes is not None:
            body = self._prefixes[key] + body
        return body.decode("utf-8", "surrogatepass")

    def marked(self, pending, markers):
        prefixes = {key: (markers[key][-1] + '\n').encode('ascii') for key in pending}
        return _PackedPrompts(self._bodies, prefixes)


def pack_prompts(items):
    """Stay with ordinary mappings for short waves and drop wide strings as we go."""
    bodies = {}
    size = 0
    for key, text in items:
        if size < _PACK_THRESHOLD:
            size += len(text)
            if size >= _PACK_THRESHOLD:
                bodies = {k: v.encode("utf-8", "surrogatepass") for k, v in bodies.items()}
        bodies[key] = text if size < _PACK_THRESHOLD else text.encode("utf-8", "surrogatepass")
    return bodies if size < _PACK_THRESHOLD else _PackedPrompts(bodies)


def _signature(number, prompts, schema):
    if not isinstance(prompts, _PackedPrompts):
        return _digest([number, prompts, schema])
    # Exactly _encode([number, prompts, schema]), without a batch-sized escape
    # buffer. Sorting is for the signature only, never for actual delivery.
    digest = hashlib.sha256(b'[' + _encode(number) + b',{')
    for i, key in enumerate(sorted(prompts)):
        if i:
            digest.update(b',')
        digest.update(_encode(key))
        digest.update(b':')
        digest.update(_encode(prompts[key]))
    digest.update(b'},' + _encode(schema) + b']')
    return digest.hexdigest()


def _read(directory):
    envelope = json.loads((Path(directory) / 'dispatch.json').read_text(encoding='utf-8'))
    data = envelope.get('data') if isinstance(envelope, dict) else None
    if (not isinstance(data, dict) or envelope.get('sha256') != _digest(data)
            or data.get('version') != 1 or not isinstance(data.get('context'), dict)
            or not isinstance(data.get('batches'), list)):
        raise ValueError('Invalid dispatch checkpoint or SHA256 mismatch')
    return data


def load_context(directory, *, for_resume=False):
    data = _read(directory)
    if for_resume:
        # Match Checkpoint.run's terminal state before reconnecting any root.
        # Lost acknowledgements and transport errors alone still need recovery.
        for batch in data['batches']:
            if not isinstance(batch, dict) or not isinstance(batch.get('failed'), dict):
                raise ValueError('Invalid dispatch failure record')
            if batch['failed']:
                raise ValueError('Cannot resume a dispatch with failed turns. Check --status and reconcile '
                                 'any partial work before starting a new plan.')
    return data['context']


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
    # A late failure supersedes the earlier answer for progress only. The
    # checkpoint keeps the original evidence even for a contradictory turn.
    usable = answers.keys() - failed.keys()
    summary = {'stage': stage, 'total': len(active),
               'received': sum(bool(answers[root]) for root in usable),
               'waiting_for': [task for root, task in roots.items()
                               if root in active and root not in answers and root not in failed]}
    if failed:
        summary['failed'] = len(failed)
    if len(usable) > summary['received']:
        summary['empty'] = len(usable) - summary['received']
    return summary


def _marker():
    return '[codex-team dispatch ' + secrets.token_hex(24) + ']'


class DispatchHistoryMixin:
    """Check the original V1 input on every matching page of the RPC's history scan."""

    _expected_dispatch = None

    def find_dispatch_turn(self, root, marker, prompt, *, timeout):
        # find_turn performs one synchronous scan, including duplicate pages.
        # Keep the expected body out of the checkpoint, logs and later lookups.
        previous = self._expected_dispatch
        self._expected_dispatch = (len(marker) + 1, prompt)
        try:
            return self.find_turn(root, marker, timeout=timeout)
        finally:
            self._expected_dispatch = previous

    def _check_history_turn(self, thread_id, turn, user, match):
        super()._check_history_turn(thread_id, turn, user, match)
        if self._expected_dispatch is None:
            return
        start, prompt = self._expected_dispatch
        # The shared scanner already matched the marker (possibly alone).
        # Compare in place, without copying large task or review bodies.
        content = user["content"]
        text = content[0]["text"]
        if len(content) != 1 or len(text) != start + len(prompt) or not text.startswith(prompt, start):
            reason = "Dispatched input differs from peer history"
        elif turn.get("status") == "completed" and turn.get("error") is not None:
            reason = "Completed dispatch has a historical error"
        else:
            return
        raise PeerRPCError(reason, failed_turns={thread_id: reason})


def _validate_delivery(batch, prompts):
    # An invalid "sent" container must never look like proof that no send began.
    for field in ('markers', 'sent', 'answers', 'failed'):
        table = batch.get(field)
        if not isinstance(table, dict) or not table.keys() <= prompts.keys():
            raise ValueError('Invalid dispatch ' + field)
    if any(v is not None and (not isinstance(v, str) or not v.strip()) for v in batch['sent'].values()):
        raise ValueError('Invalid dispatch turn ID')
    if (not isinstance(batch.get('errors'), list)
            or any(v is not None and not isinstance(v, str) for v in batch['answers'].values())):
        raise ValueError('Invalid dispatch replies')
    seen = set()
    for root in prompts:
        markers = batch['markers'].get(root)
        if not isinstance(markers, list) or len(markers) not in (1, 2):
            raise ValueError('Invalid dispatch attempts')
        for marker in markers:
            if (not isinstance(marker, str) or marker in seen
                    or not re.fullmatch(r'\[codex-team dispatch [0-9a-f]{48}\]', marker)):
                raise ValueError('Invalid dispatch marker')
            seen.add(marker)


class Checkpoint:
    def __init__(self, directory, context, *, resume=False):
        self.path = Path(directory) / 'dispatch.json'
        self.index = 0
        self._bound_turns = set()
        self.resume = resume
        if not isinstance(context, dict):
            raise ValueError('Dispatch context must be an object')
        encoded = _encode(context)
        if resume:
            self._data = _read(directory)
            if _encode(self._data['context']) != encoded:
                raise ValueError('Dispatch context changed since the original run')
        else:
            if self.path.exists():
                raise ValueError('Dispatch checkpoint already exists')
            self._data = {'version': 1, 'context': json.loads(encoded), 'batches': []}
        # Context was detached from the caller or checked against a fresh read.
        # Cache only the exact canonical suffix of a known v1 envelope.
        self._suffix = None
        self._sealed = []
        self._answer_parts = {}
        self._prefix_hash = hashlib.sha256(b'{"batches":')
        if set(self._data) == {'version', 'batches', 'context'} and type(self._data['version']) is int:
            self._suffix = b',"context":' + encoded + b',"version":1}'
        if not resume:
            self._save()

    @property
    def data(self):
        # A legacy caller may retain a nested reference, even after a save.
        # From the first exposure onward validate and encode the entire state.
        self._suffix = None
        self._sealed.clear()
        self._answer_parts.clear()
        return self._data

    @property
    def has_recorded_batch(self):
        return self.index < len(self._data['batches'])

    def _live_parts(self, batch):
        """Rebuild the live batch in canonical field order, including new ACKs."""
        answers = batch['answers']
        if min(batch) != 'answers' or any(type(k) is not str for k in answers):
            # A legacy extension sorts before answers, or keys need coercion.
            yield _encode(batch)
            return
        yield b'{"answers":{'
        for i, key in enumerate(sorted(answers)):
            if i:
                yield b','
            value = answers[key]
            cached = self._answer_parts.get(key)
            if cached is not None and cached[0] is value:
                yield cached[1]
            else:
                piece = _encode({key: value})[1:-1]
                if type(value) is str or value is None:
                    self._answer_parts[key] = (value, piece)
                yield piece
        rest = {k: v for k, v in batch.items() if k != 'answers'}
        yield b'},' + _encode(rest)[1:]

    def _save(self):
        # Embed the exact JSON we hashed. Replay order comes from the prompts,
        # workers and batch list, never the order of keys in a saved mapping.
        batches = self._data['batches']
        if self._suffix is None or self.index != len(batches):
            # Legacy extensions or recovery in the middle of an archive. Later
            # signed batches must survive an update to the current batch.
            payload = _encode(self._data)
            checksum = hashlib.sha256(payload).hexdigest()
            text = '{"sha256":"%s","data":%s}\n' % (checksum, payload.decode('ascii'))
        else:
            # Only the active batch can still receive an event. Freeze previous
            # batches on the first subsequent write, including after a restart.
            while len(self._sealed) < len(batches) - 1:
                i = len(self._sealed)
                piece = (b',' if i else b'[') + _encode(batches[i])
                self._prefix_hash.update(piece)
                self._sealed.append(piece.decode('ascii'))
            digest = self._prefix_hash.copy()
            answers = batches[-1]['answers'] if batches else None
            if self._answer_parts or (answers and any(type(v) is str and len(v) >= _LARGE_ANSWER
                                                      for v in answers.values())):
                parts = (b',' if self._sealed else b'[', *self._live_parts(batches[-1]), b']')
                for piece in parts:
                    digest.update(piece)
                # Decode lazily so the writer doesn't retain another full copy.
                tail = (p.decode('ascii') for p in parts)
            else:
                live = b''.join((b',', _encode(batches[-1]), b']')) if self._sealed else _encode(batches)
                digest.update(live)
                tail = (live.decode('ascii'),)
            digest.update(self._suffix)
            text = ''.join(('{"sha256":"', digest.hexdigest(), '","data":{"batches":',
                            *self._sealed, *tail, self._suffix.decode('ascii'), '}\n'))
            del tail  # Drop the short-path string before UTF-8 encoding.
        auto.write_text(self.path, text)

    def run(self, rpc, prompts, timeout, schema, *, stage=None):
        try:
            return self._run(rpc, prompts, timeout, schema, stage=stage)
        finally:
            # A late notification or retained checkpoint must not pin these copies.
            self._answer_parts.clear()

    def _run(self, rpc, prompts, timeout, schema, *, stage):
        deadline = time.monotonic() + timeout
        batches = self._data['batches']
        number = self.index
        self.index += 1
        signature = _signature(number, prompts, schema)
        events = getattr(rpc, 'supports_dispatch_events', False) is True
        replay = number < len(batches)
        if replay:
            batch = batches[number]
            if (not self.resume or not isinstance(batch, dict)
                    or batch.get('signature') != signature
                    or (stage is not None and batch.get('stage', stage) != stage)):
                raise ValueError('Dispatch replay mismatch at batch %d' % number)
            _validate_delivery(batch, prompts)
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
        previous_event = getattr(rpc, 'dispatch_event', None) if events else None

        # The transport's in-memory turn registry does not survive a restart.
        # Rebuild ownership in replay order, scoped to each independent root.
        if number:
            self._bound_turns.update((root, turn) for root, turn in batches[number - 1]['sent'].items()
                                     if turn is not None)
        if self._bound_turns.intersection(sent.items()):
            raise ValueError('Saved turn ID reused across dispatch batches')

        def check_binding(root, turn_id):
            if (root, turn_id) in self._bound_turns:
                # During a disconnect the transport may preserve the original
                # exception instead of propagating a secondary ACK failure.
                reason = 'Turn ID reused across dispatch batches'
                failed[root] = reason
                self._save()
                raise PeerRPCError(reason, completed_replies=replies(), failed_turns={root: reason})

        def dispatch_event(root, stage, value):
            if rpc.dispatch_event is not callback():
                return  # A late callback cannot rewrite a closed batch.
            if root not in pending:
                raise PeerRPCError('Unexpected dispatch participant')
            if stage == 'verified' and root in failed:
                return  # A late result cannot repair a conflicting binding.
            # Absence means no write has been attempted. Null is the ambiguous
            # send/ack window and always requires a marker lookup.
            if stage == 'sending':
                if root in sent:
                    return
                sent[root] = None
            elif stage in ('started', 'verified') and isinstance(value, str) and value.strip():
                if stage == 'started':
                    check_binding(root, value)
                table = answers if stage == 'verified' else sent
                if table.get(root) == value:
                    return
                if table.get(root) is not None:
                    reason = 'Conflicting dispatch ' + stage
                    raise PeerRPCError(reason, failed_turns={root: reason})
                table[root] = value
            else:
                raise PeerRPCError('Invalid dispatch event')
            self._save()
            if previous_event:
                previous_event(root, stage, value)

        # A callback must not pin the whole checkpoint and previous prompts
        # through a self-referential closure until cyclic GC runs.
        callback = weakref.ref(dispatch_event)

        def merge_answers(result, *, complete):
            changed = False
            for root in pending:
                if root in failed:
                    continue
                if root in answers:
                    # A partial batch result may omit an already verified reply.
                    if result.get(root) is not None and result[root] != answers[root]:
                        failed[root] = 'Conflicting verified replies'
                elif complete or root in result:
                    answers[root] = result.get(root)
                    changed = True
            return changed

        def replies():
            return {root: answers[root] for root in prompts if root not in failed and answers.get(root) is not None}

        def remaining():
            left = deadline - time.monotonic()
            if left <= 0:
                raise PeerRPCError('Dispatch time budget exhausted', completed_replies=replies())
            return left

        def record_error(exc):
            # An interrupted turn can still be looked up on an explicit resume.
            failed.update((root, reason) for root, reason in exc.failed_turns.items()
                          if root not in exc.interrupted_turns)
            for root in exc.unverified_replies:
                failed.setdefault(root, 'Peer permissions were not verified')
            batch['errors'].append(str(exc))
            self._save()
            for root in failed:
                exc.completed_replies.pop(root, None)
            exc.completed_replies.update(replies())

        if failed:
            raise PeerRPCError('Dispatch has failed turns: ' + str(failed),
                               completed_replies=replies(), failed_turns=dict(failed))

        pending = [root for root in prompts if root not in answers]
        if replay and pending:
            # A stopped peer may already have used inherited tools. A legacy
            # retry with a new, unsent marker still has an earlier attempt.
            protected = (getattr(rpc, 'team_members', False) is True
                         or getattr(rpc, 'inherit_permissions', False) is True)
            retry = []
            blocked = []
            for root in pending:
                if root not in sent:
                    if protected and len(markers[root]) > 1:
                        blocked.append(root + ' prior turn has uncertain effects')
                    continue
                try:
                    marker = markers[root][-1]
                    if isinstance(rpc, DispatchHistoryMixin):
                        turn = rpc.find_dispatch_turn(root, marker, prompts[root], timeout=remaining())
                    else:
                        turn = rpc.find_turn(root, marker, timeout=remaining())
                except PeerRPCError as exc:
                    if unbound_history_failure(exc, root, sent[root]):
                        blocked.append(root + ' historical failure has no matching turn ID')
                        continue
                    record_error(exc)
                    raise
                status = turn.get('status') if isinstance(turn, dict) else None
                turn_id = turn.get('turn_id') if isinstance(turn, dict) else None
                if not isinstance(turn_id, str) or not turn_id.strip():
                    blocked.append(root + ' historical turn ID unavailable')
                    continue
                if sent[root] is not None and turn_id != sent[root]:
                    blocked.append(root + ' historical turn ID mismatch')
                    continue
                if sent[root] is None:
                    # History can be the first acknowledgement after a lost RPC.
                    # Bind this marker to one turn even if it is still running.
                    check_binding(root, turn_id)
                    sent[root] = turn_id
                    if status != 'failed' and (status != 'completed' or not isinstance(turn.get('output', ''), str)):
                        self._save()
                if status == 'completed':
                    if turn.get('error') is not None:
                        failed[root] = 'Completed dispatch has a historical error'
                        self._save()
                        continue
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
                    if protected:
                        blocked.append(root + ' stopped turn has uncertain effects')
                    elif len(markers[root]) == 1:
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
            if isinstance(prompts, _PackedPrompts):
                outgoing = prompts.marked(pending, markers)
            else:
                outgoing = {root: markers[root][-1] + '\n' + prompts[root] for root in pending}
            try:
                if events:
                    rpc.dispatch_event = dispatch_event
                try:
                    result = rpc.run_turns(outgoing, remaining(), schema)
                finally:
                    if events:
                        rpc.dispatch_event = previous_event
            except MissingPeerAnswers as exc:
                result = exc.replies
                batch['errors'].append(str(exc))
            except PeerRPCError as exc:
                merge_answers(exc.completed_replies, complete=False)
                record_error(exc)
                raise
            # A normal return is a finished batch. Older transports omit
            # completed peers without a final instead of raising MissingPeerAnswers.
            # Verified events may have already persisted every final answer.
            if merge_answers(result, complete=True) or failed:
                self._save()
            if failed:
                raise PeerRPCError('Conflicting verified replies', failed_turns=dict(failed),
                                   completed_replies=replies())

        result = replies()
        if len(result) != len(prompts):
            missing = [root for root in prompts if root not in result]
            raise MissingPeerAnswers('Peer turns produced no final answer: ' + ', '.join(missing), result)
        return result
