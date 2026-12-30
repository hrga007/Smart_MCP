"""Bounded, expiring, opaque continuations; never store COM objects or bodies."""
from collections import OrderedDict
import copy
import secrets
import threading
import time


class CursorCache:
    def __init__(self, ttl=900, capacity=32, clock=time.monotonic):
        self.ttl, self.capacity, self.clock = ttl, capacity, clock
        self.states, self.lock = OrderedDict(), threading.Lock()

    def resume(self, token, scope):
        if not token:
            return {'seen': set(), 'reasons': [], 'pages': 0}
        with self.lock:
            entry = self.states.get(token) if isinstance(token, str) and len(token) < 100 else None
            if not entry or entry[0] <= self.clock() or entry[1] != scope:
                raise ValueError('Cursor expired or filters/caller changed; repeat the initial search.')
            return copy.deepcopy(entry[2])

    def save(self, scope, state):
        token = secrets.token_urlsafe(24)
        with self.lock:
            now = self.clock()
            for key in list(self.states):
                if self.states[key][0] <= now:
                    del self.states[key]
            while len(self.states) >= self.capacity:
                self.states.popitem(last=False)
            self.states[token] = (now + self.ttl, scope, copy.deepcopy(state))
        return token


MAIL = CursorCache()
THREAD = CursorCache()


def finish(cache, scope, state, result, rows_key, truncated_key, limits, key=None):
    rows = result[rows_key]
    state['seen'].update(key(row) if key else row['entry_id'] for row in rows if row.get('entry_id'))
    state['pages'] += 1
    state['reasons'] = sorted(set(state['reasons']) | (set(result['partial_reasons']) - set(limits)))
    result['partial_reasons'] = sorted(set(result['partial_reasons']) | set(state['reasons']))
    result['complete'] = not result['partial_reasons']
    result['next_cursor'] = None
    result['pagination'] = {'page': state['pages'], 'seen_count': len(state['seen']),
                            'snapshot': False, 'cursor_ttl_seconds': cache.ttl}
    if result[truncated_key] and rows:
        if len(state['seen']) < 10000:
            result['next_cursor'] = cache.save(scope, state)
        else:
            result['partial_reasons'].append('continuation_limit')
    if result['partial_reasons']:
        result['recovery_hint'] = (
            'Use next_cursor with identical filters and limits. Pages reflect the live mailbox, '
            'not a snapshot. Narrow scope after expiration; retry failed folders or bodies '
            'separately. Completing pages does not resolve earlier read/index failures.')
    return result
