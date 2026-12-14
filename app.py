# -*- coding: utf-8 -*-
"""标签清洗工作台 · 本地 Web 服务（Python 标准库，零第三方依赖）

启动: python app.py   或双击 启动.bat
访问: http://127.0.0.1:8770
"""
import os
import io
import re
import csv
import json
import datetime
import threading
import urllib.parse
import webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import core
import engines

LOCK = threading.RLock()


def now():
    return datetime.datetime.now().isoformat(timespec='seconds')


def stats(items):
    s = {'total': len(items), 'pending': 0, 'approved': 0, 'edited': 0,
         'nolabel': 0, 'unreadable': 0, 'low': 0, 'recognized': 0,
         'unrecognized': 0, 'applied': 0}
    st = core.state()
    p = core.active_profile()
    nl = set(str(x).upper() for x in p.get('no_label_types', []))
    for it in items:
        k = core.effective_status(it)
        if k in s:
            s[k] += 1
        t = str(it.get('type', '')).upper()
        if it.get('draft_source') == '识别结果' or (t and t not in nl and t != 'PENDING'):
            s['recognized'] += 1
        else:
            s['unrecognized'] += 1
        if it['conf'] in ('low', 'mid'):
            s['low'] += 1
        if it['id'] in st.get('applied', {}):
            s['applied'] += 1
    return s


def data_payload():
    with LOCK:
        items = []
        for it in core.draft_items():
            items.append({
                'id': it['id'], 'idx': it['idx'], 'folder_id': it['folder_id'],
                'label': core.effective_label(it), 'draft': it.get('draft', it['label']),
                'orig_label': it['label'], 'raw': it.get('raw', ''),
                'type': it.get('type', ''), 'conf': it.get('conf', ''),
                'state': it.get('state', ''), 'status': core.effective_status(it),
                'dirs': it['dirs'], 'rep_dir': it.get('rep_dir', ''),
                'first_image': it.get('first_image', ''),
                'first_name': it.get('first_name', ''),
                'images': it.get('images', []), 'image_count': it.get('image_count', 0),
                'note': it.get('note', ''), 'source': it.get('source', ''),
                'draft_source': it.get('draft_source', ''),
                'disk_name': core.state()['applied'].get(it['id'], it['folder_id']),
                'applied': it['id'] in core.state()['applied'],
                'readonly': it.get('readonly', False),
            })
        return {'root': core.BASE, 'items': items, 'stats': stats(items)}


def task_payload():
    units = core.load_json(core.INDEX, [])
    recs, rep = core.parse_recognition(units)
    c = core.cfg()
    sheet_files = sorted(os.path.basename(p) for p in
                        core.glob.glob(os.path.join(core.SHEETS, 'sheet_*.jpg')))
    batches = []
    for p in sorted(core.glob.glob(os.path.join(core.TASK, 'batch_*.txt'))):
        batches.append(os.path.basename(p))
    result_files = [os.path.basename(p) for p in sorted(core.glob.glob(os.path.join(core.RESULTS, '*')))
                    if os.path.isfile(p) and not os.path.basename(p).startswith('_')]
    prompt = ''
    pp = os.path.join(core.TASK, '交给AI的提示词.txt')
    if os.path.exists(pp):
        with open(pp, encoding='utf-8') as f:
            prompt = f.read()
    rules = ''
    rp = os.path.join(core.TASK, '识别规则.txt')
    if os.path.exists(rp):
        with open(rp, encoding='utf-8') as f:
            rules = f.read()
    return {
        'units': len(units), 'sheets': sheet_files, 'batches': batches,
        'result_files': result_files, 'prompt': prompt, 'rules': rules,
        'recognition': {'lines': rep['lines'], 'missing': rep['missing'][:30],
                        'missing_count': len(rep['missing']), 'extra': rep['extra'],
                        'bad': rep['bad'][:10], 'files': rep['files']},
        'paths': {'raw': core.rel(core.raw_root()), 'task': core.rel(core.TASK),
                  'results': core.rel(core.RESULTS), 'sheets': core.rel(core.SHEETS)},
        'pil': core.pil_ok(),
        'batch': core.ACTIVE_BATCH,
        'profile': core.active_profile_name(),
        'profile_data': core.active_profile(),
        'engine': engines.engine_safe((core.batch_meta() or {}).get('engine', {})),
        'columns': core.schema().get('columns', []),
        'separator': core.schema().get('separator', '|'),
        'use_dictionary': bool((core.batch_meta() or {}).get('use_dictionary')),
        'dictionary_count': len(core.dictionary()),
    }


def batch_payload():
    m = core.batch_meta() or {}
    return {
        'active': core.ACTIVE_BATCH,
        'batches': core.list_batches(),
        'profiles': core.list_profiles(),
        'active_profile': core.active_profile_name(),
        'engine': engines.engine_safe(m.get('engine', {})),
        'use_dictionary': bool(m.get('use_dictionary')),
        'created': m.get('created', ''),
        'archived_from': m.get('archived_from'),
    }


def import_recognition():
    """导入识别结果 -> 只重建初稿，人工批改记录绝不覆盖。"""
    with LOCK:
        units = core.load_json(core.INDEX, [])
        recs, rep = core.parse_recognition(units)
        items = core.build_draft(units, recs)
        core.alias_map(refresh=True)
    return {'ok': True, 'items': len(items), 'lines': rep['lines'],
            'missing': len(rep['missing']), 'bad': rep['bad'][:10],
            'dict_hits': rep.get('dict_hits', 0),
            'msg': '已导入 %d 条识别结果；未识别 %d 条保留原文件夹名作为初稿。'
                   '人工批改记录未改动。' % (rep['lines'], len(rep['missing']))}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype='application/json; charset=utf-8', extra=None):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        ln = int(self.headers.get('Content-Length') or 0)
        try:
            return json.loads(self.rfile.read(ln) or b'{}')
        except Exception:
            return {}

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path in ('/', '/index.html'):
            with open(core.P('index.html'), encoding='utf-8') as f:
                self._send(200, f.read(), 'text/html; charset=utf-8')
            return
        if u.path == '/api/status':
            c = core.cfg()
            with LOCK:
                self._json({
                    'cfg': c, 'port': c['port'], 'root': core.BASE,
                    'pil': core.pil_ok(), 'stats': stats(core.draft_items()),
                    'units': len(core.load_json(core.INDEX, [])),
                    'state_bytes': os.path.getsize(core.STATE) if os.path.exists(core.STATE) else 0,
                    'paths': {'raw': core.rel(core.raw_root()),
                              'output': core.rel(core.out_root()),
                              'work': core.rel(core.WORK)},
                    'batch': core.ACTIVE_BATCH,
                    'profile': core.active_profile_name(),
                    'engine_type': (core.batch_meta() or {}).get('engine', {}).get('type', 'paste'),
                })
            return
        if u.path == '/api/batches':
            self._json(batch_payload())
            return
        if u.path == '/api/profiles':
            name = q.get('name', [core.active_profile_name()])[0]
            self._json({'list': core.list_profiles(), 'active': core.active_profile_name(),
                        'data': core.load_json(core.profile_path(name), {})})
            return
        if u.path == '/api/engine':
            self._json({'engine': engines.engine_safe(
                (core.batch_meta() or {}).get('engine', {'type': 'paste'}))})
            return
        if u.path == '/api/recognize/status':
            self._json(engines.status())
            return
        if u.path == '/api/data':
            self._json(data_payload())
            return
        if u.path == '/api/task':
            self._json(task_payload())
            return
        if u.path == '/api/verify':
            self._json(core.verify_all())
            return
        if u.path == '/api/export':
            buf = io.StringIO()
            csv.writer(buf).writerows(core.csv_rows())
            body = ('\ufeff' + buf.getvalue()).encode('utf-8')
            self._send(200, body, 'text/csv; charset=utf-8',
                       {'Content-Disposition': 'attachment; filename="labels_reviewed.csv"'})
            return
        if u.path == '/img':
            p = q.get('p', [''])[0]
            ap = core.resolve_image(p, core.alias_map())
            if not ap:
                self._send(404, 'not found', 'text/plain; charset=utf-8')
                return
            ext = os.path.splitext(ap)[1].lower()
            ctype = {'.png': 'image/png', '.bmp': 'image/bmp', '.webp': 'image/webp',
                     '.tif': 'image/tiff', '.tiff': 'image/tiff',
                     '.gif': 'image/gif'}.get(ext, 'image/jpeg')
            with open(ap, 'rb') as f:
                self._send(200, f.read(), ctype, {'Cache-Control': 'max-age=3600'})
            return
        if u.path == '/sheet':
            n = q.get('n', [''])[0]
            if not re.fullmatch(r'\d{1,3}', n):
                self._send(404, 'not found', 'text/plain; charset=utf-8')
                return
            fp = os.path.join(core.SHEETS, 'sheet_%02d.jpg' % int(n))
            if not core.safe_under(fp) or not os.path.isfile(fp):
                self._send(404, 'not found', 'text/plain; charset=utf-8')
                return
            with open(fp, 'rb') as f:
                self._send(200, f.read(), 'image/jpeg', {'Cache-Control': 'max-age=3600'})
            return
        self._send(404, 'not found', 'text/plain; charset=utf-8')

    def do_POST(self):
        body = self._body()
        u = urllib.parse.urlparse(self.path)

        if u.path == '/api/save':
            entries = body.get('entries', {})
            valid = {it['id'] for it in core.draft_items()}
            with LOCK:
                core.reload_state()          # 防多实例空状态覆盖
                d = core.state()
                for k, v in entries.items():
                    if k not in valid:
                        continue
                    lab = core.clean_name(v.get('label'))
                    e = {'status': v.get('status', 'edited'), 'ts': now()}
                    if lab:
                        e['label'] = lab
                    d['entries'][k] = e
                # 空提交不落盘
                if entries or not d['entries']:
                    core.save_state(d)
                core.write_ledger()
            self._json({'ok': True, 'saved': len(entries)})
            return

        if u.path == '/api/import':
            self._json(import_recognition())
            return

        # ---- 批次隔离 ----
        if u.path == '/api/batch/new':
            with LOCK:
                r = core.create_batch(
                    body.get('name') or '',
                    profile=body.get('profile'),
                    engine=body.get('engine'),
                    use_dictionary=bool(body.get('use_dictionary')),
                    archive_raw=body.get('archive_raw', True))
                if r.get('ok'):
                    core.alias_map(refresh=True)
            self._json(r)
            return

        if u.path == '/api/batch/switch':
            name = body.get('name') or ''
            if name not in core.list_batches():
                self._json({'ok': False, 'msg': '批次不存在: ' + name})
                return
            with LOCK:
                core.set_batch(name)
                c = core.cfg()
                c['active_batch'] = name
                core.save_cfg(c)
                core.alias_map(refresh=True)
            self._json({'ok': True, 'batch': name, 'msg': '已切换到批次「%s」' % name})
            return

        # ---- 规则档案 ----
        if u.path == '/api/profile/save':
            name = body.get('name') or ''
            data = body.get('data') or {}
            if not name:
                self._json({'ok': False, 'msg': '规则档案名不能为空'})
                return
            if not isinstance(data, dict) or not data.get('schema', {}).get('roles'):
                self._json({'ok': False, 'msg': '规则档案缺少 schema.roles（平台需要 idx/folder_id/label 锚点）'})
                return
            with LOCK:
                core.save_profile(name, data)
            self._json({'ok': True, 'msg': '规则档案「%s」已保存' % name})
            return

        if u.path == '/api/profile/use':
            name = body.get('name') or ''
            if name not in core.list_profiles():
                self._json({'ok': False, 'msg': '规则档案不存在: ' + name})
                return
            with LOCK:
                m = core.batch_meta() or {}
                m['profile'] = name
                core.save_batch_meta(core.ACTIVE_BATCH, m)
                units = core.load_json(core.INDEX, [])
                if units:
                    core.make_tasks(units)      # 只重建任务包，不碰初稿与人工批改
            self._json({'ok': True, 'profile': name,
                        'msg': '当前批次已切换到规则档案「%s」，识别任务/提示词已按新 schema 重建' % name})
            return

        # ---- 引擎 ----
        if u.path == '/api/engine/save':
            e = dict(body.get('engine') or {})
            with LOCK:
                m = core.batch_meta() or {}
                old = dict(m.get('engine') or {})
                if e.get('api_key') == '***已配置***':
                    e['api_key'] = old.get('api_key', '')
                m['engine'] = e
                core.save_batch_meta(core.ACTIVE_BATCH, m)
            self._json({'ok': True, 'engine': engines.engine_safe(e),
                        'msg': '引擎配置已保存到当前批次'})
            return

        if u.path == '/api/dictionary/toggle':
            with LOCK:
                m = core.batch_meta() or {}
                m['use_dictionary'] = bool(body.get('enabled'))
                core.save_batch_meta(core.ACTIVE_BATCH, m)
                on = m['use_dictionary']
            self._json({'ok': True, 'enabled': on,
                        'msg': '历史词典已' + ('开启' if on else '关闭')})
            return

        if u.path == '/api/dictionary/export':
            with LOCK:
                d = core.dictionary()
                n = 0
                prefix = core.pcfg().get('no_label_prefix', 'no_label')
                for it in core.draft_items():
                    lab = core.clean_name(core.effective_label(it))
                    if not lab or lab.startswith(prefix):
                        continue
                    if lab not in d:
                        d[lab] = core.ACTIVE_BATCH
                        n += 1
                core.save_dictionary(d)
            self._json({'ok': True, 'added': n, 'total': len(d),
                        'msg': '已把本批次 %d 个标签名写入词典（共 %d 条）' % (n, len(d))})
            return

        if u.path == '/api/recognize':
            if engines.status().get('running'):
                self._json({'ok': False, 'msg': '识别任务正在运行中'})
                return
            t = threading.Thread(target=engines.run,
                                 kwargs={'force': bool(body.get('force'))}, daemon=True)
            t.start()
            self._json({'ok': True, 'msg': '识别任务已启动，请在下方查看进度'})
            return

        if u.path == '/api/paste':
            text = body.get('text') or ''
            if not text.strip():
                self._json({'ok': False, 'msg': '粘贴内容为空'})
                return
            with LOCK:
                os.makedirs(core.RESULTS, exist_ok=True)
                for old in ('auto_result.txt', 'paste_result.txt'):
                    p = os.path.join(core.RESULTS, old)
                    if os.path.isfile(p):
                        os.remove(p)          # 以最后一次粘贴为准，避免旧引擎结果干扰
                with open(os.path.join(core.RESULTS, 'paste_result.txt'),
                          'w', encoding='utf-8') as f:
                    f.write(text.strip() + '\n')
                r = import_recognition()
            self._json(r)
            return

        if u.path == '/api/rescan':
            with LOCK:
                r = core.ensure_pipeline(force=True)
                core.alias_map(refresh=True)
            self._json({'ok': True, 'msg': '已重新扫描 raw/ 并重建索引/接触表/识别任务/初稿（人工批改保留）',
                        'result': r})
            return

        if u.path == '/api/apply':
            mode = body.get('mode')
            dry = bool(body.get('dry'))
            confirm = bool(body.get('confirm'))
            with LOCK:
                r = core.do_apply(mode=mode, dry=dry, confirm=confirm)
                if not dry and r.get('ok') and mode:
                    c = core.cfg()
                    c['apply_mode'] = mode
                    core.save_cfg(c)
            self._json(r)
            return

        if u.path == '/api/config':
            c = core.cfg()
            allowed = ('apply_mode', 'label_image_policy', 'label_keywords',
                       'merge_same_name', 'md5_verify', 'backup_before_inplace',
                       'no_label_prefix', 'forced')
            changed = []
            for k in allowed:
                if k in body:
                    c[k] = body[k]
                    changed.append(k)
            with LOCK:
                core.save_cfg(c)
            self._json({'ok': True, 'changed': changed, 'cfg': c})
            return

        if u.path == '/api/rollback':
            rb = core.load_json(core.ROLLBACK, None)
            if not rb or not rb.get('ops'):
                self._json({'ok': False, 'msg': '没有可回滚的原地改名记录'})
                return
            done, errs = 0, []
            for o in reversed(rb['ops']):
                if not os.path.isdir(o['dst']):
                    errs.append('目标已不存在: ' + o['dst'])
                    continue
                if os.path.exists(o['src']):
                    errs.append('原位置已被占用: ' + o['src'])
                    continue
                os.rename(o['dst'], o['src'])
                done += 1
            core.alias_map(refresh=True)
            self._json({'ok': not errs, 'done': done, 'errors': errs[:10],
                        'msg': '已回滚 %d 处改名' % done})
            return

        self._json({'ok': False, 'msg': 'unknown api'}, 404)


def main():
    print('=' * 62)
    print('  标签清洗工作台  启动中')
    print('=' * 62)
    r = core.ensure_pipeline()
    print('  项目目录 :', core.BASE)
    print('  原始数据 :', core.raw_root())
    print('  扫描单元 :', r.get('units', 0), ' 个文件夹')
    print('  接触表   :', r.get('sheets', 0) if isinstance(r.get('sheets'), int)
          else r.get('sheets', {}).get('pages', 0), ' 页',
          '(Pillow %s)' % ('可用' if r.get('pil') else '不可用，自动用浏览器缩略图墙'))
    print('  识别结果 :', r.get('recognition_lines', 0), ' 行')
    print('  人工批改 :', len(core.state()['entries']), ' 条')
    print('  当前批次 :', r.get('batch', core.ACTIVE_BATCH))
    print('  规则档案 :', r.get('profile', core.active_profile_name()))
    print('  识别引擎 :', r.get('engine', 'paste'))
    print('  落盘模式 :', core.cfg()['apply_mode'])
    print('=' * 62)
    port = int(core.cfg()['port'])
    url = 'http://127.0.0.1:%d' % port
    print('  访问地址 :', url)
    print('  浏览器会自动打开；用完关闭本窗口即停止服务。')
    print('=' * 62)
    try:
        srv = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    except OSError as e:
        print('  端口 %d 已被占用（工作台可能已在运行）: %s' % (port, e))
        print('  直接打开浏览器即可，不要再启动第二个实例。')
        try:
            webbrowser.open(url)
        except Exception:
            pass
        return
    try:
        webbrowser.open(url)
    except Exception:
        pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n已停止')


if __name__ == '__main__':
    main()
