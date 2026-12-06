"""Archive the current client turn, never the proxy's prepared prompt/history."""
import json
import re

from .chat_context import ClientContext
from .compat.raw_archive import raw_archive
from .compat.germany.raw_text import strip_worldbook_context
from .core.store import Store, digest, encode, now


def original(message):
    context = ClientContext()
    text = context._coerce_message_text(message.get('content'))
    # Clients can echo a previously prepared user message on tool continuations.
    text = re.sub(r'<serein_live_context>.*?</serein_live_context>\s*(?:Current user message:\s*)?', '', text, flags=re.S)
    # Clean before turn identity is hashed, not only when the row is inserted.
    text = strip_worldbook_context(text)
    text = context._strip_external_context_from_user_text(text).strip()
    # Operit 的上下文摘要整块会被当成一条 user 消息灌进来；只留她真正说的最后一句。
    # 2026-12-05 容错：标题不一定在开头，等号数量与全/半角也可能变，改成全文找标题。
    _sm = re.search(r'[=＝]{2,}\s*对话摘要\s*[=＝]{2,}', text)
    if _sm:
        _head = text[:_sm.start()].strip()
        _block = text[_sm.start():]
        _lines = [line.strip() for line in _block.split('\n') if line.strip()]
        _lines = [line for line in _lines if not re.fullmatch(r'[=＝\s]*', line)]
        if _lines and re.fullmatch(r'[=＝]{2,}\s*对话摘要\s*[=＝]{2,}', _lines[0]):
            _lines = _lines[1:]
        _cand = ''
        for _l in _lines:
            _m2 = re.match(r'^(?:Current user message|当前用户消息)\s*[:：]\s*(.*)$', _l)
            if _m2:
                _cand = _m2.group(1).strip()
        if not _cand:
            _cand = _lines[-1] if _lines else ''
        text = (_head + '\n' + _cand).strip() if _head else _cand
    images = []
    content = message.get('content')
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict) or part.get('type') != 'image_url':
            continue
        image = part.get('image_url')
        url = image.get('url') if isinstance(image, dict) else image
        if isinstance(url, str) and url.startswith(('https://', 'http://', 'data:image/')):
            images.append({'kind': 'image', 'url': url})
    return {'role': message['role'], 'text': text or ('[图片]' if images else ''),
            'attachments': images}


def prepare_turn(window_id, incoming, *, history_prefix=''):
    """Stable across tool continuations/retries; only hash prior dialogue for identity."""
    history = history_prefix
    anchor = None
    for message in incoming:
        if message.get('role') not in ('user', 'assistant') or message.get('tool_calls'):
            continue
        item = original(message)
        if not item['text']:
            # A context-only user turn must not reuse an older dialogue anchor.
            # Native tool-result user messages still continue the original turn.
            if item['role'] == 'user' and not ClientContext._message_has_tool_protocol(message):
                anchor = None
            continue
        history = digest(encode([history, item]))
        if item['role'] == 'user':
            message_id = message.get('id') or message.get('message_id')
            identity = [str(message_id), item] if message_id else history
            anchor = {'key': digest(encode([window_id, identity])), 'user': item,
                      'message_id': str(message_id) if message_id else '',
                      'window_id': window_id, 'received_at': now()}
    return anchor


def _user_event(turn):
    user = turn['user']
    metadata = {'archive_version': 1, 'timestamp_source': 'proxy_received',
                'attachments': user['attachments']}
    if turn['message_id']:
        metadata['original_message_id'] = turn['message_id']
    return {'source': 'serein_chat', 'source_event_id': turn['key'] + ':user',
            'role': user['role'], 'text': user['text'], 'created_at': turn['received_at'],
            'session_id': turn['window_id'], 'conversation_id': turn['window_id'],
            'client': 'serein_chat_proxy', 'metadata': metadata}


def archive_user_turn(settings, turn):
    if turn is None:
        return {'status': 'skipped', 'reason': 'no_user_message', 'message_ids': []}
    result = raw_archive(settings).ingest([_user_event(turn)], source='serein_chat')
    return {'status': 'rejected' if result['rejected'] else 'recorded',
            'inserted': result['inserted'], 'duplicate': result['duplicate'],
            'rejected': result['rejected'], 'message_ids': [item['id'] for item in result['items'] if item.get('id')]}


def archive_turn(settings, turn, message):
    if turn is None:
        return {'status': 'skipped', 'reason': 'no_user_message'}
    items = []
    if not message.get('tool_calls'):
        answer = original({**message, 'role': 'assistant'})
        if answer['text']:
            items.append((answer, 'assistant:' + digest(encode(answer)), now(), 'response_completed'))
    events = [_user_event(turn)]
    for item, suffix, stamp, time_source in items:
        metadata = {'archive_version': 1, 'timestamp_source': time_source,
                    'attachments': item['attachments']}
        events.append({'source': 'serein_chat', 'source_event_id': turn['key'] + ':' + suffix,
                       'role': item['role'], 'text': item['text'], 'created_at': stamp,
                       'session_id': turn['window_id'], 'conversation_id': turn['window_id'],
                       'client': 'serein_chat_proxy', 'metadata': metadata})
    with Store(settings.database) as store:
        prior = []
        if any(e['role'] == 'assistant' for e in events):
            prior = store.conn.execute('SELECT id FROM raw_events WHERE session_id=? AND source_event_id LIKE ?',
                                       (turn['window_id'], turn['key'] + ':assistant:%')).fetchall()
        if prior:
            # A turn already has its reply. Anything arriving later for the same
            # turn is a replay/rollback echo: keep the first, drop the echo.
            import logging
            logging.getLogger(__name__).warning(
                'archive_turn kept first reply, dropped replay turn=%s window=%s kept=%d new_len=%d',
                turn['key'][:12], turn['window_id'], len(prior), len(events[-1]['text']))
            events = [e for e in events if e['role'] != 'assistant']
        else:
            for old in store.conn.execute('SELECT id FROM raw_events WHERE session_id=? AND source_event_id LIKE ?',
                                          (turn['window_id'], turn['key'] + ':assistant:%')).fetchall():
                store.conn.execute('DELETE FROM raw_events WHERE id=?', (old['id'],))
                try:
                    store.conn.execute('DELETE FROM raw_events_fts WHERE rowid=?', (old['id'],))
                except Exception:
                    pass
    result = raw_archive(settings).ingest(events, source='serein_chat')
    return {'status': 'rejected' if result['rejected'] else 'recorded',
            'inserted': result['inserted'], 'duplicate': result['duplicate'],
            'rejected': result['rejected'], 'message_ids': [item['id'] for item in result['items'] if item.get('id')]}


def _norm(text):
    return re.sub(r'\s+', ' ', text or '').strip()


def _bootstrap(settings, window_id, hist):
    # 新窗口或空库：把客户端带来的完整历史铺成底稿，按内容哈希幂等。
    # 先把该窗口未处理的行清掉，避免铺底和旧行重复。
    import logging
    from .core.store import Store
    with Store(settings.database) as store:
        old = store.conn.execute('SELECT id FROM raw_events r WHERE session_id=? AND NOT EXISTS '
                                 '(SELECT 1 FROM raw_processing p WHERE p.raw_id=r.id)', (window_id,)).fetchall()
        for row in old:
            store.conn.execute('DELETE FROM raw_events WHERE id=?', (row['id'],))
            try:
                store.conn.execute('DELETE FROM raw_events_fts WHERE rowid=?', (row['id'],))
            except Exception:
                pass
    events = []
    prev = ''
    for role, text in hist:
        key = 'boot:' + digest(encode({'w': window_id, 'prev': prev, 'role': role, 'text': text}))[:40]
        prev = key
        events.append({'source': 'serein_chat', 'source_event_id': key, 'role': role,
                       'text': text, 'created_at': now(), 'session_id': window_id,
                       'conversation_id': window_id, 'client': 'serein_chat_proxy',
                       'metadata': {'archive_version': 1, 'bootstrapped': True,
                                    'timestamp_source': 'bootstrap'}})
    raw_archive(settings).ingest(events, source='serein_chat')
    logging.getLogger(__name__).warning('reconcile bootstrap window=%s hist=%d', window_id, len(events))
    return len(events)


def _drop_tail(store, rows, log, window_id):
    ids = [r['id'] for r in rows]
    if not ids:
        return 0
    q = ','.join('?' * len(ids))
    if store.conn.execute('SELECT raw_id FROM raw_processing WHERE raw_id IN (%s)' % q, ids).fetchall():
        log.warning('reconcile drop_tail skipped: already processed window=%s n=%d', window_id, len(ids))
        return 0
    for row in rows:
        store.conn.execute('DELETE FROM raw_events WHERE id=?', (row['id'],))
        try:
            store.conn.execute('DELETE FROM raw_events_fts WHERE rowid=?', (row['id'],))
        except Exception:
            pass
    return len(ids)


def _legacy_align(store, raw, hist, i, j, window_id, log):
    if i < 0 or j < 0:
        return 0
    if raw[i]['role'] != hist[j][0]:
        log.warning('reconcile role mismatch without anchor window=%s raw=%s hist=%s gap=%d',
                    window_id, raw[i]['role'], hist[j][0], len(raw) - 1 - i)
        return 0
    if (len(raw) - 1 - i) > 4:
        log.warning('reconcile tail gap too deep without anchor window=%s gap=%d raw=%d hist=%d',
                    window_id, len(raw) - 1 - i, len(raw), len(hist))
        return 0
    if store.conn.execute('SELECT 1 FROM raw_processing WHERE raw_id=?', (raw[i]['id'],)).fetchone():
        return 0
    meta = json.loads(raw[i]['metadata_json'] or '{}')
    meta['edited_in_place'] = True
    store.conn.execute('UPDATE raw_events SET text=?, metadata_json=? WHERE id=?',
                       (hist[j][1], json.dumps(meta, ensure_ascii=False), raw[i]['id']))
    try:
        store.conn.execute('DELETE FROM raw_events_fts WHERE rowid=?', (raw[i]['id'],))
        store.conn.execute('INSERT INTO raw_events_fts(rowid,text,source,conversation_id,session_id) '
                           'SELECT id,text,source,conversation_id,session_id FROM raw_events WHERE id=?',
                           (raw[i]['id'],))
    except Exception:
        pass
    log.warning('reconcile legacy in-place edit window=%s', window_id)
    return 1


def reconcile_window(settings, window_id, incoming, *, probe=60):
    # 锚点是她说的话，不是第几条；文本比对忽略空白差异。
    from .core.store import Store
    import logging
    log = logging.getLogger(__name__)
    try:
        hist = []
        pending_user = None
        for message in incoming or []:
            if message.get('role') not in ('user', 'assistant') or message.get('tool_calls'):
                continue
            text = original(message)['text']
            if text:
                hist.append((message.get('role'), text))
        if len(hist) >= 2 and hist[-1][0] == 'user':
            pending_user = hist[-1]
            hist = hist[:-1]
        if not hist:
            return 0
        with Store(settings.database) as store:
            rows = store.conn.execute('SELECT id,role,text,metadata_json FROM raw_events '
                                      'WHERE session_id=? ORDER BY id DESC LIMIT ?',
                                      (window_id, probe)).fetchall()
            raw = list(reversed(rows)) if rows else []
            if pending_user and raw and raw[-1]['role'] == 'user' and _norm(raw[-1]['text']) == _norm(pending_user[1]):
                raw = raw[:-1]
            if len(raw) < 10 and len(hist) >= 20:
                return _bootstrap(settings, window_id, hist)
            if not raw:
                if len(hist) >= 8:
                    return _bootstrap(settings, window_id, hist)
                return 0
            i, j = len(raw) - 1, len(hist) - 1
            while i >= 0 and j >= 0 and raw[i]['role'] == hist[j][0] and _norm(raw[i]['text']) == _norm(hist[j][1]):
                i -= 1
                j -= 1
            if i < 0 and j < 0:
                return 0
            if j < 0:
                return _drop_tail(store, raw[i + 1:], log, window_id)
            aj = j
            while aj >= 0 and hist[aj][0] != 'user':
                aj -= 1
            if aj < 0:
                log.warning('reconcile no user anchor window=%s hist=%d raw=%d', window_id, len(hist), len(raw))
                return _legacy_align(store, raw, hist, i, j, window_id, log)
            target = hist[aj][1]
            ai = min(i, len(raw) - 1)
            anchor = None
            while ai >= 0:
                if raw[ai]['role'] == 'user' and _norm(raw[ai]['text']) == _norm(target):
                    anchor = ai
                    break
                ai -= 1
            if anchor is None:
                log.warning('reconcile anchor lost window=%s hist_j=%d raw_i=%d hist=%d raw=%d',
                            window_id, aj, i, len(hist), len(raw))
                return _legacy_align(store, raw, hist, i, j, window_id, log)
            after_raw = raw[anchor + 1:]
            after_hist = hist[aj + 1:]
            if [(_norm(r['text']), r['role']) for r in after_raw] == [(_norm(t), role) for role, t in after_hist]:
                return 0
            ids = [r['id'] for r in after_raw]
            if ids:
                q = ','.join('?' * len(ids))
                if store.conn.execute('SELECT raw_id FROM raw_processing WHERE raw_id IN (%s)' % q, ids).fetchall():
                    log.warning('reconcile tail already processed window=%s n=%d', window_id, len(ids))
                    return 0
                for row in after_raw:
                    store.conn.execute('DELETE FROM raw_events WHERE id=?', (row['id'],))
                    try:
                        store.conn.execute('DELETE FROM raw_events_fts WHERE rowid=?', (row['id'],))
                    except Exception:
                        pass
            if after_hist:
                events = []
                prev = ''
                for role, text in after_hist:
                    key = 'reconcile:' + digest(encode({'w': window_id, 'prev': prev, 'role': role, 'text': text}))[:40]
                    prev = key
                    events.append({'source': 'serein_chat', 'source_event_id': key, 'role': role,
                                   'text': text, 'created_at': now(), 'session_id': window_id,
                                   'conversation_id': window_id, 'client': 'serein_chat_proxy',
                                   'metadata': {'archive_version': 1, 'reconciled': True,
                                                'timestamp_source': 'reconcile'}})
                raw_archive(settings).ingest(events, source='serein_chat')
            log.warning('reconcile rewrote tail window=%s anchor_row=%s rewrote=%d dropped=%d',
                        window_id, anchor, len(after_hist), len(after_raw))
            return len(after_hist) + len(after_raw)
    except Exception:
        import logging as _log
        _log.getLogger(__name__).exception('reconcile_window failed window=%s', window_id)
        return -1
