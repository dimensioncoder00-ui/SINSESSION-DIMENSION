"""Secret-free failure telemetry and per-process identity. No I/O at import."""
from __future__ import annotations
import asyncio
import contextvars
import functools
import json
import logging
import os
import re
import sys
import uuid
from datetime import UTC, datetime

_context = contextvars.ContextVar('telegram_failure_context', default=None)
_identity_pid = None
_identity_nonce = None

# Retain uncertain transports by canonical session across assignment lifetimes.
_unclean_sessions = {}

def session_quarantined(assignment):
    return (os.getpid(), assignment.get('session_id')) in _unclean_sessions


def process_incarnation():
    """Stable per process, regenerated after fork; PID reuse/reboot cannot collide."""
    global _identity_pid, _identity_nonce
    pid = os.getpid()
    if pid != _identity_pid:
        _identity_nonce = uuid.uuid4().hex
        _identity_pid = pid
    return f'{_identity_nonce}:{pid}'

def failure_event(operation, exc, assignment=None):
    # Strict allowlist: never format exceptions, requests, arbitrary metadata or keys.
    current = _context.get()
    public_id = (assignment or {}).get('session_public_id')
    if current:
        correlation, inherited = current
        public_id = public_id or inherited
    else:
        correlation = uuid.uuid4().hex
    if not isinstance(public_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', public_id):
        public_id = None
    native = exc
    seen = set()
    while getattr(native, '__cause__', None) is not None and id(native) not in seen:
        seen.add(id(native))
        native = native.__cause__
    name = type(native).__name__
    name = name if re.fullmatch(r'[A-Za-z0-9_]{1,80}', name) else 'UnknownError'
    code = getattr(native, 'code', None)
    event = dict(timestamp=datetime.now(UTC).isoformat(), operation=operation,
                 session_public_id=public_id, correlation=correlation, rpc_class=name,
                 rpc_code=code if type(code) is int else None)
    logging.getLogger('telegram.safety').warning(json.dumps(event, sort_keys=True))
    return event

async def disconnect_preserving(client, assignment=None, primary=None):
    """Record cleanup separately, retaining the primary exception identity.

    A failed disconnect is not confirmed quiescence; ADS must not sync/release.
    """
    primary = primary or sys.exc_info()[1]
    try:
        await asyncio.shield(client.disconnect())
        if isinstance(assignment, dict):
            key = (os.getpid(), assignment.get('session_id'))
            if _unclean_sessions.get(key) is client:
                _unclean_sessions.pop(key)
                assignment.pop('_telegram_cleanup_failed', None)
        return True
    except BaseException as exc:
        if isinstance(assignment, dict):
            if assignment.get('session_id') is not None:
                _unclean_sessions[(os.getpid(), assignment['session_id'])] = client
            assignment['_telegram_cleanup_failed'] = True
        failure_event('disconnect', exc, assignment)
        if primary is None:
            raise
        return False
