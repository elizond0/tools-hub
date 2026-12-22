#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
工具入口站 · 监测快照自动刷新（青龙版，每 8 小时）
=====================================================================
公网只读探测 16 项（含相册带票取图 2 项 + 有趣网站链接有效性 1 项 + 二维码工具入口 1 项）+ 签到 NAS 端核对 1 项 → 生成 latest.json → PUT 到 GitHub。

设计原则（对齐云端 monitor.py 与《nas工具部署指引》§11）：
  1. 只读探测，不登录 NAS、不改服务、不碰隧道配置。
  2. 隧道地址现读 GitHub 上的 base.json / nas.json，不写死 trycloudflare 域名。
  3. 判活看实际端点，不看地址文件 updated 时间。
  4. 写操作：把快照 PUT 到 GitHub 仓库 tools-hub 的 data/latest.json，
     并追加一条记录到 data/history.json 供入口站日志页查询历史。
     历史写入失败只告警，不影响主快照；PAT 从环境变量 GH_PAT_TOOLSHUB 读取，不打印。

环境变量（青龙「环境变量」里配置，脚本本身不含任何密钥）：
  GH_PAT_TOOLSHUB  GitHub PAT（需对 elizond0/tools-hub 有 push 权限）

分母口径：固定 16 项 = 地址文件 2 + 隧道端点 4 + 相册媒体 2 + Pages 前端 7 + 有趣网站 1
（相册媒体两项 2026-12-02 起、有趣网站一项 2026-12-11 起、二维码工具入口一项 2026-12-17 起；原为 11 项）；
签到 NAS 端当天执行则另记 1 项（说明列），
不进 results 数组（保持入口站兼容），只在 stdout 日志体现。验证码工具永不纳入。

退出码：0 正常 / 1 探测到异常 / 2 脚本自身异常（含缺密钥、写 GitHub 失败）
"""
import sys, json, os, base64, datetime, urllib.request, urllib.error, urllib.parse, ssl

CTX = ssl.create_default_context()
TIMEOUT = 20
FUN_TIMEOUT = TIMEOUT   # 有趣网站为公网外站，与内部端点同口径；需单独调缩短时改这一行
UA = {'User-Agent': 'tools-hub-monitor/1.0'}

ADDR = {
    '相册展示': ('https://raw.githubusercontent.com/elizond0/album/main/base.json',
               'https://elizond0.github.io/album/base.json', 'base'),
    'PDF工具': ('https://raw.githubusercontent.com/elizond0/pdf-tools/main/nas.json',
              'https://elizond0.github.io/pdf-tools/nas.json', 'url'),
}
PAGES = {
    '相册展示-前端': 'https://elizond0.github.io/album/',
    'PDF工具-前端': 'https://elizond0.github.io/pdf-tools/',
    '什么值得买-入口': 'https://elizond0.github.io/smzdm-daily/',
    '哥俩好小游戏-入口': 'https://elizond0.github.io/gelianghao/',
    '回形针游戏-入口': 'https://elizond0.github.io/paperclip-max/',
    '液态战争-入口': 'https://elizond0.github.io/liquid-war/',
    '二维码工具-入口': 'https://elizond0.github.io/qrcode-chat/',
}
# 有趣网站：入口站折叠区里的外链。逐个探测，HTTP 200 或 Cloudflare 挑战页(403·站点存活)均算 ok。
# 折叠区新增/删除卡片时，同步改这里（三份脚本 + 页面端四处对齐）。
FUN_SITES = {
    '江山时序': 'https://deanchen.me/jiangshan-map/?lang=zh',
    # neal.fun 由 Cloudflare 保护，Python urllib 探测拿到 403（浏览器 fetch 正常 200）。
    # 该项转红属指纹拦截，非站点失效；如需监测绿改指向 sandboxels.r74n.com（作者官方源，200）。
    'Sandboxels': 'https://neal.fun/sandboxels/',
}
NAS_KEY = 'pk_38b17a8712c561e6cd80b9d1'
REPO = 'elizond0/tools-hub'
PATH = 'data/latest.json'
HISTORY_PATH = 'data/history.json'
HISTORY_LIMIT = 720   # v7.3 起 Actions 每 2 小时 1 次 ≈ 60 天；超量丢最旧，控制文件体积


def http(url, method='GET', headers=None, body=None, timeout=TIMEOUT):
    h = dict(UA)
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        # 4xx/5xx 是判据信号（如门禁 403、OPTIONS 需另判），不当作网络异常
        return e.code, e.read(), dict(e.headers)



def is_cloudflare_challenge(st, body, headers):
    """Cloudflare 挑战页判据：403 + 挑战特征 → 站点存活（非失效）。

    外站（如 neal.fun）对数据中心/青龙出口 IP 返回 Cloudflare 挑战页，
    说明站点在服务、只是拒绝自动化访问，不能当作链接失效。
    特征二选一：body 含挑战页标记，或响应头含 cf-ray / server=cloudflare。
    只对 403 生效，避免把 404/500/正常页误判为存活。"""
    if st != 403:
        return False
    text = body.decode('utf-8', 'replace') if isinstance(body, (bytes, bytearray)) else str(body or '')
    body_hit = any(m in text for m in ('Just a moment', 'cf-browser-verification',
                                       'Attention Required!', 'Checking your browser'))
    hl = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
    head_hit = ('cf-ray' in hl) or ('cloudflare' in hl.get('server', ''))
    return body_hit or head_hit

def get_addr_file(tool):
    """现读地址文件：raw 为主、Pages 兜底。返回 (地址, 说明)。"""
    raw, fallback, key = ADDR[tool]
    errs = []
    for src, url in (('raw', raw), ('pages', fallback)):
        try:
            st, b, _ = http(url + '?t=' + str(datetime.datetime.now().timestamp()))
            if st == 200:
                j = json.loads(b.decode('utf-8'))
                addr = (j.get(key) or '').rstrip('/')
                if addr:
                    return addr, '地址=' + addr
        except Exception as e:
            errs.append(src + ':' + type(e).__name__)
    raise RuntimeError('地址文件读取失败 ' + '/'.join(errs))


def probe_album_media(base):
    """相册媒体层：真取图。返回两条结果（清单+门禁、带票取图）。

    2026-12-02 新增。为什么要它：原来 11 项全是端点级状态码检查，`/api/health`、
    `/index.json` 都在 Caddy 门禁**外**，没有一项 GET 过 `/img/*`——媒体层挂了照样满分。
    实测抓到的例子：监测还在报早已失效的旧隧道域名，那一项也是 ✓。

    做法：`GET /api/media-check` 拿「几张真实媒体的路径 + 一张一次性体检票」，
    然后用这张票真的去取一张缩略图、一张源图，校验 200 + `image/*` + 体积；
    再验证「无票取图被 401 挡住」。票由服务端签发（kind=probe，10 分钟、3 次），
    监测这边不需要手机动态码，也不需要任何写权限。
    """
    name_a = '相册展示-媒体清单与门禁'
    name_b = '相册展示-带票取图(缩略图/源图/封面)'
    if not base:
        return [{'item': name_a, 'ok': False, 'detail': '地址文件失败，无法探测'},
                {'item': name_b, 'ok': False, 'detail': '地址文件失败，无法探测'}]
    try:
        st, b, hd = http(base + '/api/media-check', timeout=TIMEOUT)
    except Exception as e:
        msg = '取清单失败 %s: %s' % (type(e).__name__, str(e)[:60])
        return [{'item': name_a, 'ok': False, 'detail': msg},
                {'item': name_b, 'ok': False, 'detail': '清单拿不到，未取图'}]
    ctype = {k.lower(): v for k, v in hd.items()}.get('content-type', '')
    if st != 200 or 'json' not in ctype.lower():
        return [{'item': name_a, 'ok': False, 'detail': 'HTTP %d content-type=%s（期望 JSON）' % (st, ctype)},
                {'item': name_b, 'ok': False, 'detail': '清单拿不到，未取图'}]
    try:
        man = json.loads(b.decode('utf-8', 'ignore'))
    except Exception as e:
        return [{'item': name_a, 'ok': False, 'detail': '清单不是合法 JSON：%s' % e},
                {'item': name_b, 'ok': False, 'detail': '清单解析失败，未取图'}]

    checks = man.get('checks') or []
    ticket = str(man.get('ticket') or '')
    ok_a = bool(man.get('ok')) and bool(checks) and bool(ticket)
    det_a = '清单 %d 项；%s；%s' % (
        len(checks), man.get('gate_detail') or '门禁未说明', man.get('self_detail') or '自检未说明')
    if not ticket:
        det_a += '；没有拿到体检票'

    # 逐张验：缩略图 + 源图（最多 2 张）+ 视频封面
    ok_b, parts = True, []
    if not ticket:
        ok_b, parts = False, ['无体检票，无法取图']
    else:
        want = [c for c in checks if c.get('kind') == 'thumb'][:1]
        want += [c for c in checks if c.get('kind') == 'photo'][:2]
        want += [c for c in checks if c.get('kind') == 'poster'][:1]
        for c in want:
            p = str(c.get('path') or '')
            u = base + '/' + p + '?k=' + urllib.parse.quote(ticket, safe='')
            try:
                st2, b2, hd2 = http(u, timeout=TIMEOUT)
                ct2 = {k.lower(): v for k, v in hd2.items()}.get('content-type', '')
                ct2 = ct2.split(';')[0].strip().lower()
                # 200 或 206：如果服务器/代理支持分块，可能以 Partial Content 返回
                good = st2 in (200, 206) and ct2.startswith('image/') and len(b2) >= 512
                parts.append('%s %s %s %dB' % (p.split('/')[-1], st2, ct2 or '无类型', len(b2)))
                ok_b = ok_b and good
            except Exception as e:
                ok_b = False
                parts.append('%s 异常 %s' % (p.split('/')[-1], type(e).__name__))
        # 无票必须 401（门禁失效就等于照片在公网裸奔）
        if want:
            p0 = str(want[0].get('path') or '')
            try:
                st3, b3, hd3 = http(base + '/' + p0, timeout=TIMEOUT)
                parts.append('无票 %s' % st3)
                ok_b = ok_b and st3 == 401
            except Exception as e:
                ok_b = False
                parts.append('无票探测异常 %s' % type(e).__name__)
        if not want:
            ok_b, parts = False, ['清单里没有任何可取的媒体']
    return [{'item': name_a, 'ok': ok_a, 'detail': det_a},
            {'item': name_b, 'ok': ok_b, 'detail': '；'.join(parts)}]


def run():
    results = []
    addr_map = {}
    # ---- 地址文件 2 项 ----
    for tool in ADDR:
        try:
            addr, detail = get_addr_file(tool)
            addr_map[tool] = addr
            results.append({'item': tool + '-地址文件(base/nas.json)', 'ok': True, 'detail': detail})
        except Exception as e:
            results.append({'item': tool + '-地址文件(base/nas.json)', 'ok': False, 'detail': str(e)})

    # ---- 端点 8 项 ----
    # 相册 /api/health
    base = addr_map.get('相册展示')
    if base:
        try:
            st, b, hd = http(base + '/api/health', timeout=TIMEOUT)
            body_txt = b.decode('utf-8', 'ignore').replace(' ', '')
            ok = st == 200 and '"ok":true' in body_txt
            results.append({'item': '相册展示-隧道 /api/health', 'ok': ok,
                            'detail': 'HTTP %d body=%s ACAO=%s' % (
                                st, b.decode('utf-8', 'ignore').strip()[:40], hd.get('Access-Control-Allow-Origin', ''))})
        except Exception as e:
            results.append({'item': '相册展示-隧道 /api/health', 'ok': False, 'detail': type(e).__name__ + ': ' + str(e)[:60]})
        # 相册 /index.json
        try:
            st, b, hd = http(base + '/index.json', timeout=TIMEOUT)
            ok = st == 200 and hd.get('Cache-Control', '') == 'no-store'
            results.append({'item': '相册展示-隧道 index.json 缓存头', 'ok': ok,
                            'detail': 'HTTP %d cache-control=%s' % (st, hd.get('Cache-Control', ''))})
        except Exception as e:
            results.append({'item': '相册展示-隧道 index.json 缓存头', 'ok': False, 'detail': type(e).__name__ + ': ' + str(e)[:60]})
    else:
        for name in ('相册展示-隧道 /api/health', '相册展示-隧道 index.json 缓存头'):
            results.append({'item': name, 'ok': False, 'detail': '地址文件失败，无法探测'})

    # ---- 相册媒体层 2 项（2026-12-02 新增，真取图）----
    results += probe_album_media(base)

    # PDF 门禁 403 + OPTIONS 204
    url = addr_map.get('PDF工具')
    if url:
        try:
            st, b, hd = http(url + '/api/v1/info/status', timeout=TIMEOUT)
            results.append({'item': 'PDF工具-隧道门禁(无key)', 'ok': st == 403, 'detail': 'HTTP %d' % st})
        except Exception as e:
            results.append({'item': 'PDF工具-隧道门禁(无key)', 'ok': False, 'detail': type(e).__name__ + ': ' + str(e)[:60]})
        try:
            st, b, hd = http(url + '/api/v1/misc/compress-pdf', method='OPTIONS', timeout=TIMEOUT)
            results.append({'item': 'PDF工具-隧道预检(OPTIONS)', 'ok': st == 204,
                            'detail': 'HTTP %d ACAO=%s' % (st, hd.get('Access-Control-Allow-Origin', ''))})
        except Exception as e:
            results.append({'item': 'PDF工具-隧道预检(OPTIONS)', 'ok': False, 'detail': type(e).__name__ + ': ' + str(e)[:60]})
    else:
        for name in ('PDF工具-隧道门禁(无key)', 'PDF工具-隧道预检(OPTIONS)'):
            results.append({'item': name, 'ok': False, 'detail': '地址文件失败，无法探测'})

    # Pages 前端（遍历 PAGES，含二维码工具入口，共 7 项）
    for name, u in PAGES.items():
        try:
            st, b, hd = http(u, timeout=TIMEOUT)
            results.append({'item': name, 'ok': st == 200, 'detail': 'HTTP %d' % st})
        except Exception as e:
            results.append({'item': name, 'ok': False, 'detail': type(e).__name__ + ': ' + str(e)[:60]})

    # 有趣网站链接有效性（通用探测项）：逐个探测 FUN_SITES，全部 200 才算 ok。
    # FUN_SITES 与入口站「有趣网站」折叠区卡片一一对应，新增/删除卡片时同步改这里。
    fun_parts, fun_ok = [], True
    for name, u in FUN_SITES.items():
        try:
            st, b, hd = http(u, timeout=FUN_TIMEOUT)
            if st == 200:
                one_ok, tag = True, 'HTTP 200'
            elif is_cloudflare_challenge(st, b, hd):
                one_ok, tag = True, 'HTTP 403（Cloudflare 挑战·站点存活）'
            else:
                one_ok, tag = False, 'HTTP %d' % st
            fun_parts.append('%s %s' % (name, tag))
        except Exception as e:
            one_ok = False
            fun_parts.append('%s %s' % (name, type(e).__name__))
        fun_ok = fun_ok and one_ok
    results.append({'item': '有趣网站-链接有效性(%d)' % len(FUN_SITES),
                    'ok': fun_ok and len(FUN_SITES) > 0,
                    'detail': '；'.join(fun_parts) if fun_parts else '清单为空'})

    return results


def checkin_nas_today():
    """核对 NAS 端青龙签到任务当天是否执行：看当天日志文件是否存在。不占分母。"""
    today = datetime.datetime.now().strftime('%Y-%m-%d')
    logdir = '/ql/data/logs/scripts_checkin_v2'
    try:
        for f in os.listdir(logdir):
            if f.startswith(today) and f.endswith('.log'):
                return True, f
    except Exception as e:
        return False, type(e).__name__
    return False, '无当天日志'


def _api_url(path):
    return 'https://api.github.com/repos/%s/contents/%s' % (REPO, path)


def _auth_headers(pat):
    return {'Authorization': 'Bearer ' + pat,
            'Accept': 'application/vnd.github+json',
            'User-Agent': 'tools-hub-monitor/1.0'}


def _get_json_file(path, pat):
    """读取仓库 JSON 文件，返回 (对象, sha)；404 返回 (None, '')。"""
    st, b, _ = http(_api_url(path), headers=_auth_headers(pat), timeout=TIMEOUT)
    if st == 404:
        return None, ''
    if st != 200:
        raise RuntimeError('读取 %s 失败 HTTP %d' % (path, st))
    j = json.loads(b.decode('utf-8'))
    content = base64.b64decode(j.get('content', '')).decode('utf-8')
    return json.loads(content), j.get('sha', '')


def _put_json_file(path, obj, message, sha, pat):
    """新建或更新仓库 JSON 文件。"""
    content = base64.b64encode(json.dumps(obj, ensure_ascii=False, indent=2).encode('utf-8')).decode()
    body_obj = {'message': message, 'content': content}
    if sha:
        body_obj['sha'] = sha
    body = json.dumps(body_obj).encode('utf-8')
    st, b, _ = http(_api_url(path), method='PUT', headers=_auth_headers(pat),
                    body=body, timeout=TIMEOUT)
    if st not in (200, 201):
        raise RuntimeError('写入 %s 失败 HTTP %d: %s' % (
            path, st, b.decode('utf-8', 'ignore')[:120]))


def push_github(payload):
    """把最新快照 PUT 到 GitHub（覆盖式）。PAT 从环境变量读，不打印。"""
    pat = os.environ.get('GH_PAT_TOOLSHUB', '').strip()
    if not pat:
        raise RuntimeError('缺环境变量 GH_PAT_TOOLSHUB')
    _, sha = _get_json_file(PATH, pat)
    _put_json_file(PATH, payload,
                   'monitor: auto snapshot %s' % payload['date'], sha, pat)
    return True


def push_history(payload):
    """把本次结果追加到历史文件。失败只告警，不影响主快照。"""
    pat = os.environ.get('GH_PAT_TOOLSHUB', '').strip()
    if not pat:
        return False, '缺环境变量 GH_PAT_TOOLSHUB'
    try:
        old, sha = _get_json_file(HISTORY_PATH, pat)
        if isinstance(old, dict):
            records = old.get('records') if isinstance(old.get('records'), list) else []
        elif isinstance(old, list):
            records = old
        else:
            records = []
        rec = {'date': payload['date'], 'summary': payload['summary'],
               'results': payload['results']}
        # 同一分钟重跑只保留最后一次，避免重复
        records = [r for r in records if not (isinstance(r, dict) and r.get('date') == rec['date'])]
        records.append(rec)
        records = records[-HISTORY_LIMIT:]
        obj = {'version': 1,
               'updated': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
               'count': len(records),
               'records': records}
        _put_json_file(HISTORY_PATH, obj,
                       'monitor: append history %s' % payload['date'], sha, pat)
        return True, str(len(records))
    except Exception as e:
        return False, '%s: %s' % (type(e).__name__, e)


def main():
    try:
        results = run()
    except Exception as e:
        print('脚本自身异常：%s: %s' % (type(e).__name__, e), file=sys.stderr)
        return 2

    now = datetime.datetime.now()
    ok_n = sum(1 for r in results if r['ok'])
    total = len(results)
    payload = {
        'date': now.strftime('%Y-%m-%d %H:%M'),
        'summary': '%d/%d' % (ok_n, total),
        'results': results,
    }

    # 签到 NAS 端核对（不进分母，只在日志体现）
    ci_ok, ci_detail = checkin_nas_today()
    print('签到 NAS 端：%s（%s）' % ('当天已执行' if ci_ok else '未执行/未知', ci_detail))

    try:
        push_github(payload)
    except Exception as e:
        print('推送 GitHub 失败：%s' % e, file=sys.stderr)
        return 2

    hist_ok, hist_note = push_history(payload)
    if not hist_ok:
        print('历史记录写入失败（不影响本次快照）：%s' % hist_note, file=sys.stderr)

    print('快照已更新：%s  %s  %s' % (payload['date'], payload['summary'],
          '正常' if ok_n == total else '⚠️ %d 项异常' % (total - ok_n)))
    for r in results:
        if not r['ok']:
            print('  异常 %s：%s' % (r['item'], r['detail']))
    print('范围说明：签到 NAS 端与验证码工具不占分母；云端 automation 已停。')
    return 0 if ok_n == total else 1


if __name__ == '__main__':
    sys.exit(main())
