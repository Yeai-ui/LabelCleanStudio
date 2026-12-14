# -*- coding: utf-8 -*-
"""
标签清洗工作台 · 核心引擎

零第三方依赖（Pillow 仅用于生成接触表 jpg，缺失时自动降级为浏览器缩略图墙）。
所有路径相对项目根目录保存，整个文件夹可整体拷贝到任意位置使用。
打包成 exe 时（sys.frozen），根目录自动改为 exe 所在目录，配置/档案/数据均为外部文件。

流程（与前版清洗流程一致）：
  扫描 raw/ -> index.json -> 接触表 sheets/ -> 识别任务 work/识别任务/
  -> 导入识别结果 work/识别结果/ -> review_data.json 初稿
  -> 平台人工批改 review_state.json -> 预演/落盘(复制 output/ 或 原地改名) -> 校验/台账
"""
import os
import sys
import re
import csv
import json
import glob
import math
import shutil
import hashlib
import datetime
import unicodedata
import time
from collections import Counter, defaultdict

# 源码运行：根目录 = 本文件所在目录；打包成 exe 后：根目录 = exe 所在目录。
# 配置、规则档案、raw/、work/、output/ 一律是根目录下的外部文件，用户可随时改。
BASE = (os.path.dirname(os.path.abspath(sys.executable))
        if getattr(sys, 'frozen', False)
        else os.path.dirname(os.path.abspath(__file__)))


def P(*parts):
    return os.path.join(BASE, *parts)


CFG_PATH = P('config.json')
WORK = P('work')
INDEX = P('work', 'index.json')
DRAFT = P('work', 'review_data.json')
STATE = P('work', 'review_state.json')
APPLY_LOG = P('work', 'apply_log.json')
ROLLBACK = P('work', 'rollback.json')
LEDGER = P('work', '台账.csv')
SHEETS = P('work', 'sheets')
TASK = P('work', '识别任务')
RESULTS = P('work', '识别结果')
BACKUPS = P('work', '备份')
MANIFEST = P('work', 'output_manifest.json')

DEFAULT_CFG = {
    'project_name': '标签清洗工作台',
    'port': 8770,
    'raw_dir': 'raw',
    'output_dir': 'output',
    'image_exts': ['.jpg', '.jpeg', '.png', '.bmp', '.webp', '.tif', '.tiff'],
    'label_image_policy': 'first',
    'label_keywords': ['image', '标签', 'label', 'tag', 'spec'],
    'merge_same_name': True,
    'contact_sheet': {'enabled': True, 'per_page': 12, 'cols': 4,
                      'cell_w': 470, 'cell_h': 880, 'batch_count': 8},
    'no_label_prefix': 'no_label',
    'apply_mode': 'copy',
    'backup_before_inplace': 'rollback',
    'md5_verify': True,
    'forced': {},
    'active_batch': '批次_默认',
}

ILLEGAL = {'/': '_', '\\': '_', ':': '_', '*': '_', '?': '_',
           '"': '_', '<': '_', '>': '_', '|': '_'}


# ---------------------------------------------------------------- 基础工具
def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def atomic_json(path, obj):
    """原子写：先写 .tmp 再 os.replace，避免半截文件/多实例互相覆盖。

    Windows 上目标文件被安全软件/编辑器短暂占用时 os.replace 会抛 WinError 5，
    这里重试后回退为原地覆写，保证状态文件一定能落盘（比失败强）。
    """
    os.makedirs(os.path.dirname(path) or BASE, exist_ok=True)
    payload = json.dumps(obj, ensure_ascii=False, indent=1)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(payload)
    for attempt in range(4):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt < 3:
                time.sleep(0.15)
    try:
        os.chmod(path, 0o666)
    except OSError:
        pass
    with open(path, 'w', encoding='utf-8') as f:
        f.write(payload)
    try:
        os.remove(tmp)
    except OSError:
        pass


def cfg():
    c = dict(DEFAULT_CFG)
    c.update(load_json(CFG_PATH, {}))
    return c


def save_cfg(c):
    atomic_json(CFG_PATH, c)


# ---------------------------------------------------------------- 批次 / 规则档案
PROFILES = P('profiles')
BATCHES = P('work', 'batches')
ARCHIVE = P('历史批次')
DICT_FILE = os.path.join(PROFILES, '标签词典.json')

DEFAULT_BATCH_META = {
    'profile': '印刷规格标签_v1',
    'engine': {'type': 'paste'},
    'use_dictionary': False,
    'created': '',
}


def _safe_name(s):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', '_', str(s or '').strip())
    return s[:60] or '批次'


def batch_root(name=None):
    return os.path.join(BATCHES, _safe_name(name or ACTIVE_BATCH))


def list_batches():
    if not os.path.isdir(BATCHES):
        return []
    return sorted(d for d in os.listdir(BATCHES)
                  if os.path.isdir(os.path.join(BATCHES, d)))


def batch_meta(name=None):
    return load_json(os.path.join(batch_root(name), 'batch.json'), None)


def save_batch_meta(name, meta):
    atomic_json(os.path.join(batch_root(name), 'batch.json'), meta)


def set_batch(name, create=True):
    """切换当前批次：重算全部 work 路径常量 + 清空内存缓存。

    这是批次隔离的唯一入口。其余 900 行逻辑全部引用这些模块级常量，
    因此一行路径都不用改，已验证的落盘/自愈/防覆盖逻辑原样保留。
    """
    global ACTIVE_BATCH, WORK, INDEX, DRAFT, STATE, APPLY_LOG, ROLLBACK
    global LEDGER, SHEETS, TASK, RESULTS, BACKUPS, MANIFEST, BATCH_JSON
    global _state, _ALIAS_CACHE, FINGERPRINT
    ACTIVE_BATCH = _safe_name(name)
    br = batch_root()
    for sub in ('', 'sheets', '识别任务', '识别结果', '备份'):
        os.makedirs(os.path.join(br, sub), exist_ok=True)
    BATCH_JSON = os.path.join(br, 'batch.json')
    if create and not os.path.exists(BATCH_JSON):
        m = dict(DEFAULT_BATCH_META)
        m['name'] = ACTIVE_BATCH
        m['created'] = datetime.datetime.now().isoformat(timespec='seconds')
        atomic_json(BATCH_JSON, m)
    WORK = br
    INDEX = os.path.join(br, 'index.json')
    DRAFT = os.path.join(br, 'review_data.json')
    STATE = os.path.join(br, 'review_state.json')
    APPLY_LOG = os.path.join(br, 'apply_log.json')
    ROLLBACK = os.path.join(br, 'rollback.json')
    LEDGER = os.path.join(br, '台账.csv')
    SHEETS = os.path.join(br, 'sheets')
    TASK = os.path.join(br, '识别任务')
    RESULTS = os.path.join(br, '识别结果')
    BACKUPS = os.path.join(br, '备份')
    MANIFEST = os.path.join(br, 'output_manifest.json')
    _state = None              # 绝不能把上一批的批改状态带到新批次
    _ALIAS_CACHE = None
    FINGERPRINT = {}
    return ACTIVE_BATCH


def active_profile_name():
    return (batch_meta() or {}).get('profile') or DEFAULT_BATCH_META['profile']


def profile_path(name):
    return os.path.join(PROFILES, _safe_name(name) + '.json')


def list_profiles():
    if not os.path.isdir(PROFILES):
        return []
    return sorted(os.path.splitext(f)[0] for f in os.listdir(PROFILES)
                  if f.lower().endswith('.json')
                  and os.path.splitext(f)[0] != '标签词典')


def active_profile():
    p = load_json(profile_path(active_profile_name()), None)
    if p:
        return p
    return load_json(profile_path(DEFAULT_BATCH_META['profile']), {})


def save_profile(name, data):
    data = dict(data)
    data['name'] = _safe_name(name)
    atomic_json(profile_path(name), data)
    return data


def delete_profile(name):
    if _safe_name(name) in ('空白模板', DEFAULT_BATCH_META['profile']):
        return {'ok': False, 'msg': '内置模板不能删除'}
    p = profile_path(name)
    if os.path.isfile(p):
        os.remove(p)
    return {'ok': True}


def pcfg():
    """全局配置 + 当前规则档案的覆盖字段（看图策略/分批数/无标签前缀随规则走）。"""
    c = cfg()
    p = active_profile()
    for k in ('label_image_policy', 'label_keywords', 'batch_count', 'no_label_prefix'):
        if k in p:
            c[k] = p[k]
    return c


def schema():
    return active_profile().get('schema', {}) or {}


def roles():
    return schema().get('roles', {}) or {'idx': 1, 'folder_id': 2, 'label': 3}


def dictionary():
    return load_json(DICT_FILE, {}) or {}


def save_dictionary(d):
    atomic_json(DICT_FILE, d)


def format_hint():
    """由 schema 自动生成输出格式说明，规则正文里不再写死列数。"""
    sc = schema()
    sep = sc.get('separator', '|')
    cols = sc.get('columns', [])
    r = roles()
    lines = [
        '每行一条，用 %s 分隔，共 %d 列，不要表头，必须覆盖分配区间内每一个 idx、按 idx 递增：'
        % (sep, len(cols)),
        '    ' + sep.join(cols),
    ]
    tv = active_profile().get('type_values', [])
    if tv and r.get('type'):
        lines.append('- 第 %d 列（%s）可选值：%s'
                     % (r['type'], cols[r['type'] - 1] if r['type'] <= len(cols) else '类型',
                        ' / '.join(tv)))
    nl = active_profile().get('no_label_types', [])
    if nl:
        lines.append('- 无标签/辨认不出时填：%s' % ' 或 '.join(nl))
    if sc.get('trailing_note') and r.get('note'):
        lines.append('- 第 %d 列及之后的内容会合并为备注' % r['note'])
    return '\n'.join(lines)


def _move_into(src, dstdir):
    """移动并自动避让同名（不覆盖、不删除）。"""
    os.makedirs(dstdir, exist_ok=True)
    base = os.path.basename(src)
    dst = os.path.join(dstdir, base)
    k = 2
    while os.path.exists(dst):
        stem, ext = os.path.splitext(base)
        dst = os.path.join(dstdir, '%s-%d%s' % (stem, k, ext))
        k += 1
    shutil.move(src, dst)
    return dst


def create_batch(name, profile=None, engine=None, use_dictionary=False,
                 archive_raw=True):
    """点「这是新数据」：归档上一批 -> 建新批次 -> 切换。全程只移动/复制，不删除。"""
    new = _safe_name(name)
    if new in list_batches():
        return {'ok': False, 'msg': '批次「%s」已存在，请换个名字或直接切换' % new}
    old = ACTIVE_BATCH
    dest = os.path.join(ARCHIVE, _safe_name(old))
    archived = False
    if os.path.isdir(batch_root(old)) and os.path.exists(INDEX):
        os.makedirs(dest, exist_ok=True)
        shutil.copytree(batch_root(old), os.path.join(dest, 'work'),
                        dirs_exist_ok=True)
        archived = True
        if os.path.isdir(out_root()):
            od = os.path.join(dest, 'output')
            os.makedirs(od, exist_ok=True)
            for f in list(os.listdir(out_root())):
                p = os.path.join(out_root(), f)
                if os.path.isdir(p):
                    _move_into(p, od)
        os.makedirs(out_root(), exist_ok=True)
        if archive_raw and os.path.isdir(raw_root()):
            rd = os.path.join(dest, 'raw')
            os.makedirs(rd, exist_ok=True)
            for f in list(os.listdir(raw_root())):
                src = os.path.join(raw_root(), f)
                if os.path.isfile(src) and f.lower().endswith('.txt') and '放这里' in f:
                    continue
                _move_into(src, rd)
    set_batch(new)
    m = dict(DEFAULT_BATCH_META)
    m['name'] = new
    m['created'] = datetime.datetime.now().isoformat(timespec='seconds')
    m['profile'] = _safe_name(profile or DEFAULT_BATCH_META['profile'])
    m['engine'] = engine or {'type': 'paste'}
    m['use_dictionary'] = bool(use_dictionary)
    m['archived_from'] = old if archived else None
    atomic_json(BATCH_JSON, m)
    c = cfg()
    c['active_batch'] = new
    save_cfg(c)
    return {'ok': True, 'batch': new, 'archived': old if archived else None,
            'msg': '已新建批次「%s」；旧数据已归档，请把新数据放进 raw/' % new}


set_batch(cfg().get('active_batch') or '批次_默认')


def raw_root():
    return P(cfg()['raw_dir'])


def out_root():
    return P(cfg()['output_dir'])


def clean_name(s):
    s = unicodedata.normalize('NFKC', (s or '').strip())
    for a, b in ILLEGAL.items():
        s = s.replace(a, b)
    s = re.sub(r'\s+', '', s).strip('. ')
    return s


def rel(path):
    return os.path.relpath(path, BASE).replace('\\', '/')


def md5(path):
    h = hashlib.md5()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def safe_under(path):
    """路径必须落在项目目录内，防目录穿越。"""
    b = os.path.normpath(BASE)
    p = os.path.normpath(path)
    return p == b or p.lower().startswith(b.lower() + os.sep)


def resolve_image(p, alias=None):
    """前端 /img?p= 用。p 可为项目内相对路径或项目内绝对路径；改名后可用 alias 回退。"""
    if not p:
        return None
    q = str(p).replace('\\', '/')
    cand = os.path.normpath(q if os.path.isabs(q) else os.path.join(BASE, q))
    if not safe_under(cand):
        return None
    if os.path.isfile(cand):
        return cand
    if alias:
        parts = q.split('/')
        for i, seg in enumerate(parts):
            if seg in alias and alias[seg] != seg:
                np = '/'.join(parts[:i] + [alias[seg]] + parts[i + 1:])
                c2 = os.path.normpath(np if os.path.isabs(np) else os.path.join(BASE, np))
                if safe_under(c2) and os.path.isfile(c2):
                    return c2
    return None


def pil_ok():
    try:
        import PIL  # noqa: F401
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 阶段 A：扫描
def _imgs_in(path, exts):
    try:
        return sorted(f for f in os.listdir(path)
                      if os.path.splitext(f)[1].lower() in exts)
    except OSError:
        return []


def pick_label_image(paths, c):
    """标签图：默认第一张；可配 keyword 优先。"""
    if c.get('label_image_policy') == 'keyword':
        kws = [k.lower() for k in c.get('label_keywords', [])]
        for p in paths:
            if any(k in os.path.basename(p).lower() for k in kws):
                return p
    return paths[0] if paths else ''


def scan_units():
    """递归 raw/ 找含图片的文件夹；同名跨父目录合并为一个条目（跨目录副本合并逻辑）。

    index.json 里只存相对路径，保证整个项目目录可移植。
    """
    c = pcfg()
    exts = set(e.lower() for e in c['image_exts'])
    root = raw_root()
    groups = {}
    if os.path.isdir(root):
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            imgs = [f for f in sorted(filenames)
                    if os.path.splitext(f)[1].lower() in exts]
            if not imgs:
                continue
            d = os.path.relpath(dirpath, root).replace('\\', '/')
            parent = os.path.dirname(d)
            name = os.path.basename(dirpath.rstrip(os.sep))
            key = name if c.get('merge_same_name') else d
            g = groups.setdefault(key, {'folder_id': name,
                                         'pairs': [], 'by_dir': {}})
            g['pairs'].append((d, parent))
            g['by_dir'][d] = [rel(os.path.join(dirpath, f)) for f in imgs]

    units = []
    for i, (key, g) in enumerate(
            sorted(groups.items(), key=lambda kv: (kv[1]['pairs'][0][0], kv[0])), 1):
        pairs = sorted(g['pairs'])
        paths = [p for p, _ in pairs]                 # 完整相对路径（复制模式列文件用）
        dirs = sorted(set(pp for _, pp in pairs))      # 父目录（结构与台账/自愈逻辑一致）
        rep = paths[0]
        all_imgs = []
        for p in paths:
            all_imgs.extend(g['by_dir'][p])
        first = pick_label_image(g['by_dir'][rep], c)
        units.append({
            'idx': i, 'id': 'n%d' % i, 'folder_id': g['folder_id'],
            'dirs': dirs, 'src_dirs': paths, 'rep_dir': os.path.dirname(rep) or '.',
            'first_image': first, 'first_name': os.path.basename(first) if first else '',
            'images': all_imgs, 'images_by_dir': g['by_dir'],
            'image_count': len(all_imgs),
        })
    atomic_json(INDEX, units)
    return units


# ---------------------------------------------------------------- 阶段 A：接触表
def make_contact_sheets(units):
    """沿用 build_index.py：每页 12 格、4 列、470x880。无 Pillow 时降级为 HTML 缩略图墙。"""
    c = cfg()
    cs = c.get('contact_sheet', {})
    os.makedirs(SHEETS, exist_ok=True)
    os.makedirs(TASK, exist_ok=True)
    os.makedirs(RESULTS, exist_ok=True)
    for f in glob.glob(os.path.join(SHEETS, 'sheet_*.jpg')):
        try:
            os.remove(f)
        except OSError:
            pass
    if not cs.get('enabled', True) or not pil_ok() or not units:
        return {'mode': 'html', 'pages': 0, 'pil': pil_ok()}

    from PIL import Image, ImageOps, ImageDraw, ImageFont

    def load_font(size):
        for fp in [r'C:/Windows/Fonts/arial.ttf', r'C:/Windows/Fonts/segoeui.ttf',
                   r'C:/Windows/Fonts/calibri.ttf']:
            if os.path.exists(fp):
                return ImageFont.truetype(fp, size)
        return ImageFont.load_default()

    font = load_font(26)
    small = load_font(20)
    per = int(cs.get('per_page', 12))
    cols = int(cs.get('cols', 4))
    cw, ch = int(cs.get('cell_w', 470)), int(cs.get('cell_h', 880))
    pages = math.ceil(len(units) / per)
    for pg in range(pages):
        chunk = units[pg * per:(pg + 1) * per]
        rows = math.ceil(len(chunk) / cols)
        sheet = Image.new('RGB', (cols * cw, rows * (ch + 34)), (24, 26, 30))
        draw = ImageDraw.Draw(sheet)
        for j, u in enumerate(chunk):
            r, col = divmod(j, cols)
            x0, y0 = col * cw, r * (ch + 34)
            draw.rectangle([x0, y0, x0 + cw, y0 + 32], fill=(38, 90, 160))
            draw.text((x0 + 8, y0 + 3), '#%03d  %s' % (u['idx'], u['folder_id']),
                      font=font, fill=(255, 255, 255))
            ap = resolve_image(u.get('first_image'))
            if not ap:
                continue
            try:
                im = ImageOps.exif_transpose(Image.open(ap)).convert('RGB')
            except Exception as e:
                draw.text((x0 + 10, y0 + 60), 'IMAGE ERROR %s' % e,
                          font=small, fill=(255, 80, 80))
                continue
            w, h = im.size
            scale = min(cw / w, ch / h)
            nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
            im = im.resize((nw, nh), Image.LANCZOS)
            px, py = x0 + (cw - nw) // 2, y0 + 34 + (ch - nh) // 2
            sheet.paste(im, (px, py))
            draw.rectangle([px, py, px + nw, py + nh], outline=(90, 100, 115), width=1)
        sheet.save(os.path.join(SHEETS, 'sheet_%02d.jpg' % (pg + 1)), quality=87)
    return {'mode': 'jpg', 'pages': pages, 'pil': True}


# ---------------------------------------------------------------- 阶段 A：识别任务
# 规则正文已迁到 profiles/*.json（可按批次整份替换）。
# 输出格式说明由 format_hint() 依据 profile['schema'] 自动生成，不再写死 6 列。


def make_tasks(units):
    """由当前规则档案生成：识别规则、分批模板、可直接复制给 AI 的提示词。

    列数 / 列名 / 分隔符 / 哪一列是标签名，全部来自 profile['schema']，
    换一批规律不同的数据只需换规则档案，不改代码。
    """
    os.makedirs(TASK, exist_ok=True)
    os.makedirs(RESULTS, exist_ok=True)
    p = active_profile()
    c = pcfg()
    sc = schema()
    sep = sc.get('separator', '|')
    cols = sc.get('columns', ['idx', 'folder_id', '标签名'])
    pname = p.get('name', '未命名规则')
    n = max(1, int(c.get('batch_count', 8)))
    per = math.ceil(len(units) / n) if units else 0
    batches = []
    for b in range(n):
        chunk = units[b * per:(b + 1) * per] if per else []
        if not chunk and b > 0:
            continue
        letter = chr(ord('A') + b)
        fn = 'batch_%s.txt' % letter
        lines = ['# 批次 %s  idx %s..%s  共 %d 条' %
                 (letter, chunk[0]['idx'] if chunk else '-',
                  chunk[-1]['idx'] if chunk else '-', len(chunk)),
                 '# 规则档案: %s' % pname,
                 '# 输出格式(%d 列, 无表头, 分隔符「%s」): %s' %
                 (len(cols), sep, sep.join(cols)),
                 '# 把填好的结果另存到本批次的 识别结果/ 下，本文件只是模板']
        for u in chunk:
            lines.append(sep.join([str(u['idx']), u['folder_id']] +
                                  [''] * max(0, len(cols) - 2)))
        with open(os.path.join(TASK, fn), 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
        batches.append({'name': fn, 'start': chunk[0]['idx'] if chunk else None,
                        'end': chunk[-1]['idx'] if chunk else None,
                        'count': len(chunk)})

    rules_text = p.get('inspect', '') + '\n\n【输出格式】\n' + format_hint() + '\n'
    with open(os.path.join(TASK, '识别规则.txt'), 'w', encoding='utf-8') as f:
        f.write(rules_text)

    cs = cfg().get('contact_sheet', {})
    pages = max(1, math.ceil(len(units) / max(1, int(cs.get('per_page', 12)))))
    last = chr(ord('A') + max(0, len(batches) - 1))
    extra = ('\n补充要求：\n' + p['prompt_extra']) if p.get('prompt_extra') else ''
    prompt = (
        '请按规则识别这一批标签，把结果写成 %d 列分隔文件。\n\n'
        '规则档案：%s\n'
        '项目目录：%s\n'
        '当前批次：%s\n'
        '索引文件：%s （每条含 idx / folder_id / first_image 相对路径 / images）\n'
        '接触表：%s/sheet_01.jpg ~ sheet_%02d.jpg （每页 12 格，标题含 #编号 与原文件夹名）\n'
        '识别规则：%s/识别规则.txt\n'
        '分批模板：%s/batch_A.txt ~ batch_%s.txt\n'
        '结果目录：%s\n\n'
        '要求：\n'
        '1. 对每一个 idx，用索引里的 first_image 打开原图判定；规则见「识别规则.txt」。\n'
        '2. 输出每行：%s ，共 %d 列，不要表头，不要漏号，列分隔符是「%s」。\n'
        '3. 把结果保存到「结果目录」下（.txt 或 .csv 均可），然后告诉我，'
        '我会在工作台点「导入识别结果」，再进入人工复核。\n%s\n'
    ) % (len(cols), pname, BASE, ACTIVE_BATCH, INDEX, SHEETS, pages,
         TASK, TASK, last, RESULTS, sep.join(cols), len(cols), sep, extra)
    with open(os.path.join(TASK, '交给AI的提示词.txt'), 'w', encoding='utf-8') as f:
        f.write(prompt)
    return {'batches': batches, 'rules': '识别规则.txt', 'prompt': prompt,
            'profile': pname, 'columns': cols,
            'sheets': len(glob.glob(os.path.join(SHEETS, 'sheet_*.jpg')))}


# ---------------------------------------------------------------- 阶段 A：识别结果
def parse_recognition(units):
    """按当前规则档案的 schema 解析识别结果。

    列数、列名、分隔符、哪一列是标签名/类型/置信度/备注，全部由
    profile['schema']['roles'] 决定；role 序号为 0 表示该列不存在，用默认值。
    """
    recs = {}
    report = {'files': [], 'bad': [], 'missing': [], 'extra': [], 'lines': 0,
              'dict_hits': 0}
    valid = {u['idx'] for u in units}
    sc = schema()
    sep = sc.get('separator', '|')
    cols = sc.get('columns', [])
    r = roles()
    trailing = bool(sc.get('trailing_note'))
    need = max([int(v) for v in r.values() if isinstance(v, int) and v > 0] or [1])
    header0 = (cols[0] if cols else 'idx').lower()
    use_dict = bool((batch_meta() or {}).get('use_dictionary'))
    dic = dictionary() if use_dict else {}

    for p in sorted(glob.glob(os.path.join(RESULTS, '*'))):
        if not os.path.isfile(p):
            continue
        ext = os.path.splitext(p)[1].lower()
        base = os.path.basename(p)
        if base.startswith('_') or ext not in ('.txt', '.csv'):
            continue
        report['files'].append(base)
        try:
            with open(p, encoding='utf-8-sig') as f:
                raw_lines = f.read().splitlines()
        except UnicodeDecodeError:
            with open(p, encoding='gbk') as f:
                raw_lines = f.read().splitlines()
        rows = []
        if ext == '.csv':
            for parts in csv.reader(raw_lines):
                if not parts:
                    continue
                rows.append([x.strip() for x in parts])
        else:
            for ln in raw_lines:
                ln = ln.strip().strip('`').strip()
                if not ln or ln.startswith('#'):
                    continue
                rows.append([x.strip() for x in ln.split(sep)])
        for parts in rows:
            if not parts:
                continue
            if parts[0].strip().lower() in ('idx', '序号', '编号') or \
                    parts[0].strip().lower() == header0:
                continue                       # 表头
            if len(parts) < need:
                report['bad'].append(('列数不足(需%d): ' % need) + sep.join(parts)[:90])
                continue

            def col(role, default=''):
                i = int(r.get(role, 0) or 0)
                if i <= 0 or i > len(parts):
                    return default
                return parts[i - 1]

            idx_s = col('idx')
            if not idx_s.isdigit():
                report['bad'].append('idx 非数字: ' + sep.join(parts)[:90])
                continue
            idx = int(idx_s)
            raw = col('label')
            typ = (col('type', 'PENDING') or 'PENDING').upper()
            conf = (col('conf', 'none') or 'none').lower()
            # 没有类型列的档案，无标签词会直接写在标签名列 -> 归一化成类型
            p = active_profile()
            nl_words = set(str(x).upper() for x in
                          (p.get('no_label_types', []) + p.get('unreadable_types', [])))
            if typ == 'PENDING' and raw.strip().upper() in nl_words:
                typ = raw.strip().upper()
            ni = int(r.get('note', 0) or 0)
            if ni and trailing and ni <= len(parts):
                note = sep.join(parts[ni - 1:])
            else:
                note = col('note', '-') or '-'
            if use_dict and raw and raw in dic:
                report['dict_hits'] += 1
                conf = 'high'
                note = '[词典命中·%s] %s' % (dic.get(raw, ''), note)
            recs[idx] = {'idx': idx, 'folder_id': col('folder_id'), 'raw': raw,
                         'type': typ, 'conf': conf, 'note': note}
            report['lines'] += 1
    report['missing'] = sorted(valid - set(recs))
    report['extra'] = sorted(set(recs) - valid)
    return recs, report


# ---------------------------------------------------------------- 状态（防覆盖）
_state = None


def reload_state():
    """每次 save/apply 前从磁盘重读，杜绝多实例空状态覆盖批改记录。"""
    global _state
    d = load_json(STATE, {'entries': {}, 'applied': {}})
    d.setdefault('entries', {})
    d.setdefault('applied', {})
    _state = d
    return _state


def state():
    global _state
    if _state is None:
        reload_state()
    return _state


def save_state(d):
    global _state
    _state = d
    atomic_json(STATE, d)


def entry(it):
    return state()['entries'].get(it['id'], {})


def effective_label(it):
    return entry(it).get('label') or it['label']


def effective_status(it):
    if it.get('type') == 'DONE':
        return 'done'
    e = entry(it)
    if e.get('status'):
        return e['status']
    return {'ok': 'pending', 'no_label': 'nolabel',
            'unreadable': 'unreadable', 'PENDING': 'pending'}.get(
        it.get('state'), 'pending')


def draft_items():
    return load_json(DRAFT, {'items': []}).get('items', [])


# ---------------------------------------------------------------- 阶段 A：初稿
def build_draft(units, recs=None):
    """沿用 merge_plan.py：no_label 顺延、重名 -2、非法字符清理、强制答案、台账。

    关键：只重建初稿 review_data.json，绝不改写 review_state.json —— 人工批改永远不丢。
    """
    c = pcfg()
    p = active_profile()
    if recs is None:
        recs, _ = parse_recognition(units)
    prefix = c.get('no_label_prefix', 'no_label')
    nl_list = [str(x).upper() for x in
               p.get('no_label_types', ['NO_LABEL', 'UNREADABLE'])]
    ur_set = set(str(x).upper() for x in p.get('unreadable_types', ['UNREADABLE']))
    forced = {int(k): v for k, v in (c.get('forced') or {}).items()}

    used_nl = set()
    for root in (raw_root(), out_root()):
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, _ in os.walk(root):
            for d in dirnames:
                m = re.fullmatch(re.escape(prefix) + r'(\d+)', d)
                if m:
                    used_nl.add(int(m.group(1)))
    counter = max(used_nl) if used_nl else 0

    used_names = defaultdict(int)
    used_final = set()
    items = []
    for u in units:
        idx = u['idx']
        r = recs.get(idx)
        if r:
            raw, typ, conf, note, src = r['raw'], r['type'], r['conf'], r['note'], '识别结果'
        else:
            raw, typ, conf, note, src = u['folder_id'], 'PENDING', 'none', '待识别（未导入识别结果）', '原文件夹名'
        if idx in forced:
            raw, typ, conf = forced[idx], 'FORCED', 'high'
            note = '用户确认强制答案；' + note

        if typ in nl_list or not clean_name(raw):
            counter += 1
            label = '%s%d' % (prefix, counter)
            st = 'unreadable' if typ in ur_set else 'no_label'
        else:
            label = clean_name(raw)
            st = 'ok'

        cnt = used_names[label] + 1
        final = label if cnt == 1 else '%s-%d' % (label, cnt)
        while final in used_final:
            cnt += 1
            final = '%s-%d' % (label, cnt)
        used_names[label] = cnt
        used_final.add(final)

        items.append({
            'id': u['id'], 'idx': idx, 'folder_id': u['folder_id'],
            'label': final, 'draft': final, 'raw': raw, 'type': typ,
            'conf': conf, 'state': st, 'dirs': u['dirs'], 'rep_dir': u['rep_dir'],
            'first_image': u['first_image'], 'first_name': u['first_name'],
            'images': u['images'], 'image_count': u['image_count'],
            'note': note, 'source': u['rep_dir'], 'draft_source': src,
            'current_name': u['folder_id'], 'readonly': False,
        })
    atomic_json(DRAFT, {'root': BASE, 'items': items,
                         'built': datetime.datetime.now().isoformat(timespec='seconds')})
    write_ledger()
    return items


# ---------------------------------------------------------------- 台账
LEDGER_HEADER = ['序号', '目录', '原文件夹名', '标签名(现文件夹名)', '识别原文',
                 '标签类型', '置信度', '审核状态', '图片数', '第一张标签图', '备注',
                 '初稿来源', '落盘模式']


def csv_rows():
    c = cfg()
    rows = [LEDGER_HEADER]
    n = 0
    for it in draft_items():
        label = effective_label(it)
        st = effective_status(it)
        n += 1
        rows.append([n, it['rep_dir'], it['folder_id'], label, it.get('raw', ''),
                     it.get('type', ''), it.get('conf', ''), st,
                     it.get('image_count', 0), it.get('first_image', ''),
                     it.get('note', ''), it.get('draft_source', ''), c['apply_mode']])
    return rows


def write_ledger():
    with open(LEDGER, 'w', newline='', encoding='utf-8-sig') as f:
        csv.writer(f).writerows(csv_rows())


# ---------------------------------------------------------------- 磁盘自愈
FINGERPRINT = {}
_ALIAS_CACHE = None


def rebuild_fingerprint():
    global FINGERPRINT
    idx = defaultdict(set)
    root = raw_root()
    if os.path.isdir(root):
        for dirpath, dirnames, filenames in os.walk(root):
            for fn in filenames:
                if os.path.splitext(fn)[1].lower() in (
                        '.jpg', '.jpeg', '.png', '.bmp', '.webp', '.tif', '.tiff'):
                    idx[fn].add(os.path.basename(dirpath))
    FINGERPRINT = dict(idx)


def fingerprint_name(it):
    votes = Counter()
    for p in it.get('images', [])[:10]:
        names = FINGERPRINT.get(os.path.basename(p))
        if names and len(names) == 1:
            votes[next(iter(names))] += 1
    return votes.most_common(1)[0][0] if votes else None


def locate_src(it, u, d):
    """以磁盘为准探测真实文件夹名（兼容已改过名、用户手动改名、指纹反查）。"""
    cands = []

    def add(x):
        if x and x not in cands:
            cands.append(x)

    add(state()['applied'].get(it['id']))
    add(it.get('current_name'))
    add(it.get('label'))
    add(effective_label(it))
    add(clean_name(effective_label(it)))
    add(it.get('folder_id'))
    add(fingerprint_name(it))
    for n in cands:
        p = os.path.join(raw_root(), d, n)
        if os.path.isdir(p):
            return n, p
    return None, None


def alias_map(refresh=False):
    """缓存别名表：/img 每个请求都调用，不能每次都全盘 os.walk。"""
    global _ALIAS_CACHE
    if _ALIAS_CACHE is not None and not refresh:
        return _ALIAS_CACHE
    m = {}
    items = draft_items()
    units = {u['id']: u for u in load_json(INDEX, [])}
    rebuild_fingerprint()
    for it in items:
        u = units.get(it['id'])
        if not u:
            continue
        cur = state()['applied'].get(it['id']) or it['folder_id']
        for d in u['dirs']:
            name, _ = locate_src(it, u, d)
            if name:
                cur = name
                break
        for a in (it['folder_id'], it.get('current_name'), it['label'], effective_label(it)):
            if a:
                m[a] = cur
    _ALIAS_CACHE = m
    return m


# ---------------------------------------------------------------- 落盘
def _assign_final(items):
    final, used, fixed = {}, set(), []
    for it in items:
        base = clean_name(effective_label(it))
        if not base:
            return None, None, '存在空标签名: ' + it['id']
        name, k = base, 2
        while name.lower() in used:
            name, k = '%s-%d' % (base, k), k + 1
        used.add(name.lower())
        final[it['id']] = name
        if name != effective_label(it):
            fixed.append({'id': it['id'], 'from': effective_label(it), 'to': name})
    return final, fixed, None


def do_apply(mode=None, dry=False, confirm=False):
    """落盘。mode=copy 复制 raw -> output/<标签名>/（源只读、MD5 校验、幂等）；
    mode=inplace 原地改名（先写 rollback.json / 可选全量备份，需二次确认）。"""
    c = cfg()
    mode = mode or c['apply_mode']
    reload_state()
    units = {u['id']: u for u in load_json(INDEX, [])}
    items = draft_items()
    if not items:
        return {'ok': False, 'msg': '尚无初稿数据：请把原始数据放进 raw/ 后重启工作台', 'ops': 0}
    final, fixed, err = _assign_final(items)
    if err:
        return {'ok': False, 'msg': err, 'ops': 0}

    res = {'ok': True, 'mode': mode, 'dry': dry, 'ops': 0, 'files': 0,
           'bytes': 0, 'already': 0, 'suffix_fixed': fixed, 'dup_skipped': 0,
           'errors': [], 'preview': []}

    if mode == 'copy':
        os.makedirs(out_root(), exist_ok=True)
        manifest = load_json(MANIFEST, {})
        # 已存在但不属于本批的目录名，纳入冲突集合（由 _assign_final 结果再加后缀）
        ops = []
        for it in items:
            tgt = final[it['id']]
            u = units.get(it['id'])
            if not u:
                continue
            dst_dir = os.path.join(out_root(), tgt)
            sig = [it['id']]
            if manifest.get(tgt, {}).get('ids') == sig and os.path.isdir(dst_dir):
                res['already'] += 1
                continue
            src_files = []
            for d in u.get('src_dirs', u['dirs']):
                p = os.path.join(raw_root(), d)
                if not os.path.isdir(p):
                    res['errors'].append('源目录不存在: ' + d)
                    continue
                for fn in sorted(os.listdir(p)):
                    fp = os.path.join(p, fn)
                    if os.path.isfile(fp):
                        src_files.append((fp, fn))
            ops.append({'id': it['id'], 'tgt': tgt, 'dst_dir': dst_dir,
                         'src_files': src_files})
        if res['errors']:
            return {'ok': False, 'msg': '源目录缺失', 'ops': 0, 'errors': res['errors'][:20]}
        # 预检：目标名冲突 + 非法字符
        seen = {}
        for o in ops:
            k = o['tgt'].lower()
            if k in seen:
                res['errors'].append('目标名冲突: %s (%s / %s)' % (o['tgt'], seen[k], o['id']))
            seen[k] = o['id']
            if any(ch in o['tgt'] for ch in '/\\:*?"<>|'):
                res['errors'].append('目标名含非法字符: ' + o['tgt'])
            if os.path.isdir(o['dst_dir']) and manifest.get(o['tgt'], {}).get('ids') != [o['id']]:
                res['errors'].append('目标目录已存在且不属于本批次: ' + o['dst_dir'])
        if res['errors']:
            return {'ok': False, 'msg': '预检未通过', 'ops': 0, 'errors': res['errors'][:20]}

        for o in ops:
            res['ops'] += 1
            if len(res['preview']) < 12:
                res['preview'].append('%s -> output/%s  (%d 文件)' %
                                     (o['id'], o['tgt'], len(o['src_files'])))
            if dry:
                # 预演也按同批重复规则精确计数，避免 dry-run 数字与实际应用不一致
                seen = {}
                for sp, fn in o['src_files']:
                    if fn in seen and (not c.get('md5_verify') or md5(sp) == md5(seen[fn])):
                        res['dup_skipped'] += 1
                        continue
                    seen[fn] = sp
                    res['files'] += 1
                    res['bytes'] += os.path.getsize(sp)
                continue
            os.makedirs(o['dst_dir'], exist_ok=True)
            nbytes = 0
            copied = 0
            for sp, fn in o['src_files']:
                dp = os.path.join(o['dst_dir'], fn)
                if os.path.exists(dp):
                    if c.get('md5_verify') and md5(sp) == md5(dp):
                        res['dup_skipped'] += 1
                        continue
                    stem, ext = os.path.splitext(fn)
                    k = 2
                    while os.path.exists(os.path.join(o['dst_dir'], '%s-%d%s' % (stem, k, ext))):
                        k += 1
                    dp = os.path.join(o['dst_dir'], '%s-%d%s' % (stem, k, ext))
                shutil.copy2(sp, dp)
                if c.get('md5_verify') and md5(sp) != md5(dp):
                    res['errors'].append('MD5 不一致: ' + fn)
                nbytes += os.path.getsize(dp)
                copied += 1
            res['files'] += copied
            res['bytes'] += nbytes
            manifest[o['tgt']] = {'ids': [o['id']], 'files': res['files'],
                                  'built': datetime.datetime.now().isoformat(timespec='seconds')}
        if dry:
            res['msg'] = ('DRY-RUN 复制模式: 待处理 %d 个标签 / %d 个文件 / %.1fMB；'
                          '同批重复文件将跳过 %d 个；已就位 %d；自动加后缀 %d 条' %
                          (res['ops'], res['files'], res['bytes'] / 1048576,
                           res['dup_skipped'], res['already'], len(fixed)))
            return res
        atomic_json(MANIFEST, manifest)
        res['msg'] = ('已复制 %d 个标签文件夹 / %d 个文件 / %.1fMB；'
                      '同批重复文件跳过 %d；已就位 %d；自动加后缀 %d 条' %
                      (res['ops'], res['files'], res['bytes'] / 1048576,
                       res['dup_skipped'], res['already'], len(fixed)))

    elif mode == 'inplace':
        if not dry and not confirm:
            return {'ok': False, 'msg': '原地改名会修改原始数据，请在平台勾选二次确认后再执行', 'ops': 0}
        rebuild_fingerprint()
        ops = []
        for it in items:
            tgt = final[it['id']]
            u = units.get(it['id'])
            if not u:
                continue
            for d in u['dirs']:
                src_name, src = locate_src(it, u, d)
                if not src:
                    res['errors'].append('源不存在: %s / %s' % (d, it['id']))
                    continue
                dst = os.path.join(raw_root(), d, tgt)
                if os.path.normcase(os.path.normpath(src)) == os.path.normcase(os.path.normpath(dst)):
                    res['already'] += 1
                    continue
                ops.append({'id': it['id'], 'dir': d, 'src': src, 'dst': dst,
                            'old': src_name, 'new': tgt})
        seen = {}
        for o in ops:
            if not os.path.isdir(o['src']):
                res['errors'].append('源不存在: ' + o['src'])
            k = os.path.normcase(os.path.normpath(o['dst']))
            if k in seen:
                res['errors'].append('目标名冲突: %s (%s / %s)' % (o['new'], seen[k], o['id']))
            seen[k] = o['id']
            if os.path.exists(o['dst']) and os.path.normcase(os.path.normpath(o['dst'])) != \
                    os.path.normcase(os.path.normpath(o['src'])):
                res['errors'].append('目标已存在且不属于本条目: ' + o['dst'])
            if any(ch in o['new'] for ch in '/\\:*?"<>|'):
                res['errors'].append('目标名含非法字符: ' + o['new'])
        if res['errors']:
            return {'ok': False, 'msg': '预检未通过', 'ops': 0, 'errors': res['errors'][:20]}
        res['ops'] = len(ops)
        for o in ops[:12]:
            res['preview'].append('%s  %s -> %s' % (o['dir'], o['old'], o['new']))
        if dry:
            res['msg'] = ('DRY-RUN 原地模式: 待改名 %d 处 / 已就位 %d 处 / 自动加后缀 %d 条' %
                          (res['ops'], res['already'], len(fixed)))
            return res
        # 备份
        bk = c.get('backup_before_inplace', 'rollback')
        if bk == 'full':
            dest = os.path.join(BACKUPS, datetime.datetime.now().strftime('%Y%m%d_%H%M%S'))
            shutil.copytree(raw_root(), dest)
        atomic_json(ROLLBACK, {'time': datetime.datetime.now().isoformat(timespec='seconds'),
                               'mode': 'inplace', 'ops': ops})
        for o in ops:
            os.rename(o['src'], o['dst'])
        res['msg'] = ('已原地改名 %d 处 / 已就位 %d 处 / 自动加后缀 %d 条；'
                      '回滚清单 work/rollback.json 已写入' %
                      (len(ops), res['already'], len(fixed)))
    else:
        return {'ok': False, 'msg': '未知落盘模式: ' + str(mode), 'ops': 0}

    # 写回状态（自动加后缀要同步，防止下次又改一遍）
    if not dry:
        with_state = state()
        for f in fixed:
            e = with_state['entries'].setdefault(f['id'], {})
            e['label'] = f['to']
            e.setdefault('status', 'edited')
            e['ts'] = datetime.datetime.now().isoformat(timespec='seconds')
        for it in items:
            with_state['applied'][it['id']] = final[it['id']]
        save_state(with_state)
        log = load_json(APPLY_LOG, [])
        log.append({'time': datetime.datetime.now().isoformat(timespec='seconds'),
                    'mode': mode, 'ops': res['ops'], 'files': res['files'],
                    'bytes': res['bytes'], 'fixed': fixed})
        atomic_json(APPLY_LOG, log)
        write_ledger()
        alias_map(refresh=True)
    return res


# ---------------------------------------------------------------- 校验
def verify_all():
    c = cfg()
    items = draft_items()
    units = load_json(INDEX, [])
    prefix = pcfg().get('no_label_prefix', 'no_label')
    rep = {'mode': c['apply_mode'], 'items': len(items), 'units': len(units),
           'ledger_rows': 0, 'illegal': [], 'missing_folder': [], 'img_missing': [],
           'nl_numbers': [], 'nl_continuous': True, 'leftover_timestamp': [],
           'output_dirs': 0, 'output_files': 0, 'output_bytes': 0,
           'md5_bad': [], 'state_bytes': os.path.getsize(STATE) if os.path.exists(STATE) else 0}

    rows = []
    if os.path.exists(LEDGER):
        with open(LEDGER, encoding='utf-8-sig', newline='') as f:
            rows = list(csv.reader(f))[1:]
    rep['ledger_rows'] = len(rows)

    labels = []
    for r in rows:
        if len(r) < 10:
            continue
        d, label, first_img = r[1], r[3], r[9]
        labels.append(label)
        if any(ch in label for ch in '/\\:*?"<>|'):
            rep['illegal'].append(label)
        p = os.path.join(raw_root(), d, label)
        p2 = os.path.join(out_root(), label)
        if not (os.path.isdir(p) or os.path.isdir(p2)):
            rep['missing_folder'].append(p)
        if first_img:
            ap = resolve_image(first_img, alias_map())
            if not ap:
                rep['img_missing'].append(first_img)

    nl = sorted(int(m.group(1)) for x in labels
                if (m := re.fullmatch(re.escape(prefix) + r'(\d+)', x)))
    rep['nl_numbers'] = nl
    rep['nl_continuous'] = (not nl) or nl == list(range(nl[0], nl[-1] + 1))

    root = raw_root()
    if os.path.isdir(root):
        for dirpath, dirnames, _ in os.walk(root):
            for d in dirnames:
                if re.match(r'^\d{14}-', d):
                    rep['leftover_timestamp'].append(d)

    if os.path.isdir(out_root()):
        for d in os.listdir(out_root()):
            dp = os.path.join(out_root(), d)
            if os.path.isdir(dp):
                rep['output_dirs'] += 1
                for f in os.listdir(dp):
                    fp = os.path.join(dp, f)
                    if os.path.isfile(fp):
                        rep['output_files'] += 1
                        rep['output_bytes'] += os.path.getsize(fp)

    rep['pass'] = (not rep['illegal'] and not rep['missing_folder']
                   and not rep['img_missing'] and not rep['md5_bad'])
    return rep


# ---------------------------------------------------------------- 启动编排
def ensure_pipeline(force=False):
    """启动即自动完成分类：扫描 -> 索引 -> 接触表 -> 识别任务 -> 识别结果 -> 初稿台账。
    已有 index.json 时默认复用，绝不覆盖已导入的识别结果与人工批改。
    """
    existed = os.path.exists(INDEX)
    if existed and not force:
        units = load_json(INDEX, [])
        recs, rrep = parse_recognition(units)
        return {'ok': True, 'reused': True, 'units': len(units),
                'recognition_lines': rrep['lines'],
                'batch': ACTIVE_BATCH, 'profile': active_profile_name(),
                'engine': (batch_meta() or {}).get('engine', {}).get('type', 'paste'),
                'pil': pil_ok(), 'sheets': len(glob.glob(os.path.join(SHEETS, 'sheet_*.jpg')))}
    units = scan_units()
    sheets = make_contact_sheets(units)
    tasks = make_tasks(units)
    recs, rrep = parse_recognition(units)
    items = build_draft(units, recs)
    return {'ok': True, 'reused': False, 'units': len(units), 'items': len(items),
            'sheets': sheets, 'batches': len(tasks['batches']),
            'recognition_lines': rrep['lines'],
            'recognition_missing': len(rrep['missing']),
            'batch': ACTIVE_BATCH, 'profile': active_profile_name(),
            'engine': (batch_meta() or {}).get('engine', {}).get('type', 'paste'),
            'pil': pil_ok(), 'html_fallback': sheets['mode'] == 'html'}
