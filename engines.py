# -*- coding: utf-8 -*-
"""识别引擎适配器（零第三方依赖）

统一入口：run() 在后台线程里跑，前端轮询 status() 拿进度。
三种引擎，配置存在「当前批次」的 batch.json 里，换批次互不影响：

  paste             默认。不联网、不装东西、不要 Key：平台生成提示词 + 图包，
                    你把 WorkBuddy（或任何 AI）返回的结果粘回来，平台按 schema 校验导入。
  openai_compatible 直连任意 OpenAI 兼容的多模态端点，三元组 base_url/api_key/model。
                    逐张原图识别、并发、重试、断点续跑（已识别的 idx 不重跑不重烧额度）。
  custom            自定义脚本钩子：stdin 收 JSON，stdout 收结果行，接本地模型/自己的脚本。
"""
import os
import re
import json
import time
import base64
import threading
import datetime
import subprocess
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor

import core

STATE = {
    'running': False, 'ok': None, 'type': '', 'done': 0, 'total': 0,
    'failed': 0, 'msg': '待运行', 'started': '', 'finished': '',
    'report': None,
}
_WLOCK = threading.Lock()

MIME = {'.png': 'image/png', '.bmp': 'image/bmp', '.webp': 'image/webp',
        '.tif': 'image/tiff', '.tiff': 'image/tiff', '.gif': 'image/gif'}


def now():
    return datetime.datetime.now().isoformat(timespec='seconds')


def status():
    with _WLOCK:
        return dict(STATE)


def _set(**kw):
    with _WLOCK:
        STATE.update(kw)


def engine_safe(engine):
    """返回给前端的配置副本，api_key 打码，避免明文回显。"""
    e = dict(engine or {})
    if e.get('api_key'):
        e['api_key'] = '***已配置***'
    return e


def partial_path():
    return os.path.join(core.RESULTS, '_partial_recognize.jsonl')


def result_path():
    # 不能以下划线开头：core.parse_recognition 会跳过 _ 开头的文件
    return os.path.join(core.RESULTS, 'auto_result.txt')


def _load_partial():
    d = {}
    p = partial_path()
    if not os.path.isfile(p):
        return d
    with open(p, encoding='utf-8') as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            try:
                o = json.loads(ln)
                d[int(o['idx'])] = o['line']
            except Exception:
                pass
    return d


def _append_partial(idx, line):
    with _WLOCK:
        with open(partial_path(), 'a', encoding='utf-8') as f:
            f.write(json.dumps({'idx': idx, 'line': line}, ensure_ascii=False) + '\n')


def _write_result(lines):
    """lines: {idx: 完整数据行}。以最后一次识别为准，清掉旧的粘贴结果。"""
    os.makedirs(core.RESULTS, exist_ok=True)
    paste = os.path.join(core.RESULTS, 'paste_result.txt')
    if os.path.isfile(paste):
        os.remove(paste)
    with open(result_path(), 'w', encoding='utf-8') as f:
        for idx in sorted(lines):
            f.write(lines[idx] + '\n')


def _extract_lines(text, expected_idx=None):
    """从模型返回里抽数据行：去 markdown 代码块、表头、解释文字，按 idx 归位。"""
    t = (text or '').strip()
    if t.startswith('```'):
        t = re.sub(r'^```[a-zA-Z]*\s*', '', t)
        t = re.sub(r'\s*```\s*$', '', t)
    sc = core.schema()
    sep = sc.get('separator', '|')
    r = core.roles()
    need = max([int(v) for v in r.values() if isinstance(v, int) and v > 0] or [1])
    ipos = int(r.get('idx', 1) or 1) - 1
    out = {}
    for ln in t.splitlines():
        ln = ln.strip().strip('`').strip()
        if not ln or ln.startswith('#'):
            continue
        parts = [x.strip() for x in ln.split(sep)]
        if len(parts) < need or ipos >= len(parts) or not parts[ipos].isdigit():
            continue
        idx = int(parts[ipos])
        if expected_idx is not None and idx != expected_idx:
            continue
        out[idx] = sep.join(parts)
    return out


def _image_uri(u):
    ap = core.resolve_image(u.get('first_image'))
    if not ap:
        return None
    ext = os.path.splitext(ap)[1].lower()
    with open(ap, 'rb') as f:
        b = base64.b64encode(f.read()).decode('ascii')
    return 'data:%s;base64,%s' % (MIME.get(ext, 'image/jpeg'), b)


def _system_prompt():
    p = core.active_profile()
    sc = core.schema()
    sep = sc.get('separator', '|')
    cols = sc.get('columns', [])
    return ('你是工业标签识别助手。严格按下面的规则读图，只输出数据行，'
            '不要解释、不要 markdown 代码块、不要表头。\n\n'
            + p.get('inspect', '') + '\n\n【输出格式】\n' + core.format_hint()
            + '\n\n列顺序：' + sep.join(cols))


def _endpoint(base_url):
    b = (base_url or '').rstrip('/')
    if b.endswith('/chat/completions'):
        return b
    return b + '/chat/completions'


def _call_api(engine, system, user_text, image_uri):
    body = {
        'model': engine.get('model') or '',
        'messages': [
            {'role': 'system', 'content': system},
            {'role': 'user', 'content': [
                {'type': 'text', 'text': user_text},
                {'type': 'image_url', 'image_url': {'url': image_uri}},
            ]},
        ],
        'temperature': 0,
        'max_tokens': int(engine.get('max_tokens', 512)),
    }
    headers = {'Content-Type': 'application/json'}
    key = engine.get('api_key') or ''
    if key:
        headers['Authorization'] = 'Bearer ' + key
    req = urllib.request.Request(
        _endpoint(engine.get('base_url')),
        data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
        headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=int(engine.get('timeout', 60))) as r:
        d = json.loads(r.read().decode('utf-8'))
    return d['choices'][0]['message']['content']


def _api_one(u, engine, system):
    uri = _image_uri(u)
    if not uri:
        raise RuntimeError('找不到原图: ' + str(u.get('first_image')))
    user_text = ('请识别这一张标签图。只输出 1 行数据，idx 必须等于 %d，'
                 'folder_id 用 %s。不要输出其它内容。'
                 % (u['idx'], u['folder_id']))
    last = None
    for attempt in range(int(engine.get('max_retries', 2)) + 1):
        try:
            return _extract_lines(_call_api(engine, system, user_text, uri), u['idx'])
        except Exception as e:
            last = e
            if attempt < int(engine.get('max_retries', 2)):
                time.sleep(0.6 * (attempt + 1))
    raise RuntimeError('重试后仍失败: %s' % last)


def _custom_all(units, engine, system):
    payload = {'profile': core.active_profile(), 'schema': core.schema(),
              'system_prompt': system, 'format_hint': core.format_hint(),
              'units': units, 'project': core.BASE, 'batch': core.ACTIVE_BATCH}
    p = subprocess.run(engine.get('cmd') or '', shell=True,
                       input=json.dumps(payload, ensure_ascii=False),
                       capture_output=True, text=True, encoding='utf-8',
                       timeout=int(engine.get('timeout', 300)))
    if p.returncode != 0:
        raise RuntimeError('自定义脚本退出码 %d: %s' % (p.returncode, (p.stderr or '')[:400]))
    return _extract_lines(p.stdout)


def _impl(force=False):
    meta = core.batch_meta() or {}
    engine = meta.get('engine') or {'type': 'paste'}
    typ = engine.get('type', 'paste')
    units = core.load_json(core.INDEX, [])
    if not units:
        return {'ok': False, 'type': typ, 'msg': '当前批次还没有扫描到单元，请先点「重新扫描 raw/」'}
    if force and os.path.isfile(partial_path()):
        os.remove(partial_path())
    if typ == 'paste':
        return {'ok': True, 'type': 'paste', 'lines': 0,
                'msg': ('当前引擎是 WorkBuddy / 粘贴：复制「交给 AI 的提示词」发给 WorkBuddy，'
                        '把返回的数据行粘到下方文本框，点「粘贴导入」即可。零依赖、零 Key。')}

    lines = _load_partial()
    todo = [u for u in units if u['idx'] not in lines]
    _set(total=len(units), done=len(lines), failed=0,
         msg='待识别 %d 条（已完成 %d 条，断点续跑跳过）' % (len(todo), len(lines)))
    if not todo:
        _write_result(lines)
        return {'ok': True, 'type': typ, 'lines': len(lines),
                'msg': '全部 %d 条已在断点缓存中，已生成结果文件，点「导入识别结果」即可。' % len(lines)}

    system = _system_prompt()
    failed = []

    def bump(ok, err=None):
        with _WLOCK:
            STATE['done'] += 1
            if not ok:
                STATE['failed'] += 1
                if err and len(STATE.setdefault('_errs', [])) < 8:
                    STATE['_errs'].append(str(err)[:160])
            STATE['msg'] = '识别中 %d / %d，失败 %d' % (STATE['done'], STATE['total'], STATE['failed'])

    if typ == 'openai_compatible':
        if not engine.get('base_url') or not engine.get('model'):
            return {'ok': False, 'type': typ, 'msg': '未配置 base_url / model，请在「引擎」面板填写，或切回粘贴引擎'}
        workers = max(1, min(16, int(engine.get('workers', 4))))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(_api_one, u, engine, system): u for u in todo}
            for fu in futs:
                u = futs[fu]
                try:
                    got = fu.result()
                    if not got:
                        raise RuntimeError('模型未返回符合 schema 的数据行')
                    for idx, line in got.items():
                        if idx not in lines:
                            lines[idx] = line
                            _append_partial(idx, line)
                    bump(True)
                except Exception as e:
                    failed.append('idx %d: %s' % (u['idx'], e))
                    bump(False, e)
    elif typ == 'custom':
        try:
            got = _custom_all(todo, engine, system)
            for idx, line in got.items():
                if idx not in lines:
                    lines[idx] = line
                    _append_partial(idx, line)
            with _WLOCK:
                STATE['done'] = STATE['total']
                STATE['msg'] = '自定义脚本返回 %d 行' % len(got)
        except Exception as e:
            return {'ok': False, 'type': typ, 'msg': '自定义引擎失败: %s' % e}
    else:
        return {'ok': False, 'type': typ, 'msg': '未知引擎类型: ' + str(typ)}

    _write_result(lines)
    _set(msg='完成：成功 %d 条，失败 %d 条' % (len(lines), len(failed)))
    return {'ok': True, 'type': typ, 'lines': len(lines), 'failed': len(failed),
            'errors': failed[:10],
            'msg': ('识别完成：%d / %d 条已写入结果文件，点「导入识别结果」进入初稿。'
                    '失败 %d 条可再点一次「一键识别」断点续跑。'
                    % (len(lines), len(units), len(failed)))}


def run(force=False):
    _set(running=True, ok=None, started=now(), finished='', report=None,
         msg='启动中', done=0, total=0, failed=0)
    _WLOCK.acquire()
    try:
        STATE['_errs'] = []
    finally:
        _WLOCK.release()
    try:
        rep = _impl(force=force)
    except Exception as e:
        rep = {'ok': False, 'msg': '识别异常: %s' % e}
    _set(running=False, ok=rep.get('ok'), finished=now(),
         msg=rep.get('msg', ''), report=rep)
    return rep
