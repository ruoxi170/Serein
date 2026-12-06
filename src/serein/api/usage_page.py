"""usage 缓存面板：只读 /data/usage.jsonl，不碰前端构建。2026-12-05"""
import json, os, time
from pathlib import Path
from fastapi import APIRouter
from fastapi.responses import HTMLResponse, JSONResponse

PATH = '/data/usage.jsonl'
TOKEN = Path('/secrets/api-token')


def _rows(n=60):
    if not os.path.exists(PATH):
        return []
    out = []
    with open(PATH, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            u = d.get('usage') or {}
            p = int(u.get('prompt_tokens') or 0)
            c = int((u.get('prompt_tokens_details') or {}).get('cached_tokens') or u.get('prompt_cache_hit_tokens') or 0)
            out.append({'ts': d.get('ts'), 'model': d.get('model'), 'window': d.get('window'),
                        'prompt': p, 'cached': c, 'ratio': (c / p) if p else 0.0,
                        'completion': int(u.get('completion_tokens') or 0)})
    return out[-n:]


def usage_page_routes():
    router = APIRouter()

    @router.get('/v1/usage/recent')
    def usage_recent(n: int = 50):
        return {'items': _rows(max(1, min(n, 500)))}

    @router.get('/usage', response_class=HTMLResponse)
    def usage_page(n: int = 60, key: str = ''):
        try:
            expected = TOKEN.read_text('utf-8').strip()
        except Exception:
            expected = ''
        if not key or key != expected:
            return HTMLResponse('<meta charset="utf-8"><h3>需要 key 参数：/usage?key=你的网关密钥</h3>', status_code=401)
        rows = _rows(max(1, min(n, 500)))
        body = ''.join(
            '<tr><td>%s</td><td>%s</td><td>%s</td><td>%d</td><td>%d</td><td>%.1f%%</td><td>%d</td></tr>' % (
                time.strftime('%m-%d %H:%M:%S', time.localtime(r['ts'])) if r['ts'] else '-',
                r['model'] or '-', r['window'] or '-', r['prompt'], r['cached'],
                r['ratio'] * 100, r['completion']) for r in reversed(rows))
        avg = (sum(r['ratio'] for r in rows) / len(rows)) if rows else 0.0
        html = ('<!doctype html><meta charset="utf-8"><title>缓存面板</title>'
                '<style>body{font-family:-apple-system,sans-serif;background:#111;color:#ddd;padding:16px}'
                'table{border-collapse:collapse;width:100%%;font-size:13px}'
                'th,td{padding:4px 8px;border-bottom:1px solid #333;text-align:right}'
                'th:first-child,td:first-child{text-align:left}'
                'h3{font-weight:500}span{color:#7bd88f}</style>'
                '<h3>最近 %d 轮 · 平均命中率 <span>%.1f%%</span></h3>'
                '<table><tr><th>时间</th><th>模型</th><th>窗口</th><th>prompt</th><th>cached</th><th>命中率</th><th>回复</th></tr>'
                '%s</table>') % (len(rows), avg * 100, body)
        return HTMLResponse(html)

    return router
