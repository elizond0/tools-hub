#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
入口站 · 手动探测（本地版）—— 与青龙 monitor_snapshot.py 的 run() 逐条对齐
==========================================================================
诊断用：在本地把 16 项探测原样跑一遍。
红线：**判据必须与 scripts/monitor_snapshot.py 的 run() 一致**，否则手动数据进历史后
      与定时数据不可比。若那边改了 PAGES / 路径 / 判据，本文件同步改。
      页面端 index.html 里的同名逻辑也遵循同一口径（三处同源）。

16 项 = 地址文件 2 + 端点 8 + 相册媒体 2 + 相册取图 1（2026-12-02 起，原为 11 项）
      + 有趣网站链接有效性 1（折叠区外链聚合项，与青龙 FUN_SITES 同源）
      + 二维码工具入口 1（Pages 前端，2026-12-17 起）。
新增的媒体两项真去 GET /img/*、/video/* 拿字节，不再只看端点状态码。

用法：
    python3 manual_probe.py           # 人读
    python3 manual_probe.py --json    # JSON（字段与页面导出、latest.json 一致）
"""

import sys
import json
import time
import datetime
import urllib.request
import urllib.error
import urllib.parse

TIMEOUT = 15
UA = "Mozilla/5.0 (compatible; hub-manual-probe/1.0)"

ADDR = {
    "相册展示": "https://elizond0.github.io/album/base.json",
    "PDF工具": "https://elizond0.github.io/pdf-tools/nas.json",
}
PAGES = {
    "相册展示-前端": "https://elizond0.github.io/album/",
    "PDF工具-前端": "https://elizond0.github.io/pdf-tools/",
    "什么值得买-入口": "https://elizond0.github.io/smzdm-daily/",
    "哥俩好小游戏-入口": "https://elizond0.github.io/gelianghao/",
    "回形针游戏-入口": "https://elizond0.github.io/paperclip-max/",
    "液态战争-入口": "https://elizond0.github.io/liquid-war/",
    "二维码工具-入口": "https://elizond0.github.io/qrcode-chat/",
}
# 有趣网站：入口站折叠区里的外链。逐个探测，HTTP 200 或 Cloudflare 挑战页(403·站点存活)均算 ok。
# FUN_SITES 与入口站「有趣网站」折叠区卡片、青龙 monitor_snapshot.py 一一对应，
# 新增/删除卡片时三处同步改（青龙 / 本文件 / 页面端 index.html）。
FUN_SITES = {
    "江山时序": "https://deanchen.me/jiangshan-map/?lang=zh",
    # neal.fun 由 Cloudflare 保护，Python urllib 探测拿到 403（浏览器 fetch 正常 200）。
    # 该项转红属指纹拦截，非站点失效；如需监测绿改指向 sandboxels.r74n.com（作者官方源，200）。
    "Sandboxels": "https://neal.fun/sandboxels/",
}


def http(url, method="GET", headers=None, timeout=TIMEOUT):
    """返回 (status, body_bytes, headers_dict)；失败 status=0。"""
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(65536), {k: v for k, v in r.headers.items()}
    except urllib.error.HTTPError as e:
        try:
            b = e.read(65536)
        except Exception:
            b = b""
        return e.code, b, {k: v for k, v in (e.headers or {}).items()}
    except Exception:
        return 0, b"", {}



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
    """与 monitor_snapshot.py 的 get_addr_file 同判据。"""
    url = ADDR[tool]
    st, b, _ = http(url + "?t=%d" % int(time.time() * 1000))
    if st != 200:
        raise RuntimeError("HTTP %d" % st)
    d = json.loads(b.decode("utf-8", "ignore"))
    addr = (d.get("base") or d.get("url") or "").strip()
    if not addr:
        raise RuntimeError("地址字段为空")
    return addr, "地址=" + addr


def probe_album_media(base):
    """相册媒体层：真取图。与 monitor_snapshot.py 的 probe_album_media 同判据。

    做法：GET /api/media-check 拿「几张真实媒体的路径 + 一张一次性体检票」，
    用票真取 1 缩略图 + 2 源图 + 1 封面，判 200 + image/* + ≥512B；
    再反验「无票取图必须 401」——门禁失效就等于照片在公网裸奔。
    票由服务端签发（kind=probe，10 分钟、3 次），本地不需要动态码。
    """
    name_a = "相册展示-媒体清单与门禁"
    name_b = "相册展示-带票取图(缩略图/源图/封面)"
    if not base:
        return [{"item": name_a, "ok": False, "detail": "地址文件失败，无法探测"},
                {"item": name_b, "ok": False, "detail": "地址文件失败，无法探测"}]
    try:
        st, b, hd = http(base + "/api/media-check")
    except Exception as e:
        msg = "取清单失败 %s: %s" % (type(e).__name__, str(e)[:60])
        return [{"item": name_a, "ok": False, "detail": msg},
                {"item": name_b, "ok": False, "detail": "清单拿不到，未取图"}]
    ctype = {k.lower(): v for k, v in hd.items()}.get("content-type", "")
    if st != 200 or "json" not in ctype.lower():
        return [{"item": name_a, "ok": False, "detail": "HTTP %d content-type=%s（期望 JSON）" % (st, ctype)},
                {"item": name_b, "ok": False, "detail": "清单拿不到，未取图"}]
    try:
        man = json.loads(b.decode("utf-8", "ignore"))
    except Exception as e:
        return [{"item": name_a, "ok": False, "detail": "清单不是合法 JSON：%s" % e},
                {"item": name_b, "ok": False, "detail": "清单解析失败，未取图"}]

    checks = man.get("checks") or []
    ticket = str(man.get("ticket") or "")
    ok_a = bool(man.get("ok")) and bool(checks) and bool(ticket)
    det_a = "清单 %d 项；%s；%s" % (
        len(checks), man.get("gate_detail") or "门禁未说明", man.get("self_detail") or "自检未说明")
    if not ticket:
        det_a += "；没有拿到体检票"

    ok_b, parts = True, []
    if not ticket:
        ok_b, parts = False, ["无体检票，无法取图"]
    else:
        want = [c for c in checks if c.get("kind") == "thumb"][:1]
        want += [c for c in checks if c.get("kind") == "photo"][:2]
        want += [c for c in checks if c.get("kind") == "poster"][:1]
        for c in want:
            p = str(c.get("path") or "")
            u = base + "/" + p + "?k=" + urllib.parse.quote(ticket, safe="")
            st2, b2, hd2 = http(u)
            ct2 = {k.lower(): v for k, v in hd2.items()}.get("content-type", "")
            ct2 = ct2.split(";")[0].strip().lower()
            # 200 或 206：支持分块的服务器会回 Partial Content
            good = st2 in (200, 206) and ct2.startswith("image/") and len(b2) >= 512
            parts.append("%s %s %s %dB" % (p.split("/")[-1], st2, ct2 or "无类型", len(b2)))
            ok_b = ok_b and good
        if want:
            p0 = str(want[0].get("path") or "")
            st3, b3, hd3 = http(base + "/" + p0)
            parts.append("无票 %s" % st3)
            ok_b = ok_b and st3 == 401
        else:
            ok_b, parts = False, ["清单里没有任何可取的媒体"]
    return [{"item": name_a, "ok": ok_a, "detail": det_a},
            {"item": name_b, "ok": ok_b, "detail": "；".join(parts)}]


def run():
    results = []
    addr_map = {}

    # ---- 地址文件 2 项 ----
    for tool in ADDR:
        try:
            addr, detail = get_addr_file(tool)
            addr_map[tool] = addr
            results.append({"item": tool + "-地址文件(base/nas.json)", "ok": True, "detail": detail})
        except Exception as e:
            results.append({"item": tool + "-地址文件(base/nas.json)", "ok": False, "detail": str(e)[:80]})

    # ---- 相册 2 项 ----
    base = addr_map.get("相册展示")
    if base:
        try:
            st, b, hd = http(base + "/api/health")
            body = b.decode("utf-8", "ignore")
            ok = st == 200 and '"ok":true' in body.replace(" ", "")
            results.append({"item": "相册展示-隧道 /api/health", "ok": ok,
                            "detail": "HTTP %d body=%s ACAO=%s" % (st, body.strip()[:40],
                                                                   hd.get("Access-Control-Allow-Origin", ""))})
        except Exception as e:
            results.append({"item": "相册展示-隧道 /api/health", "ok": False, "detail": str(e)[:80]})
        try:
            st, b, hd = http(base + "/index.json")
            cc = hd.get("Cache-Control", "")
            results.append({"item": "相册展示-隧道 index.json 缓存头", "ok": st == 200 and cc == "no-store",
                            "detail": "HTTP %d cache-control=%s" % (st, cc)})
        except Exception as e:
            results.append({"item": "相册展示-隧道 index.json 缓存头", "ok": False, "detail": str(e)[:80]})
    else:
        for n in ("相册展示-隧道 /api/health", "相册展示-隧道 index.json 缓存头"):
            results.append({"item": n, "ok": False, "detail": "地址文件失败，无法探测"})

    # ---- 相册媒体层 2 项（2026-12-02 新增，真取图）----
    results += probe_album_media(base)

    # ---- PDF 2 项 ----
    url = addr_map.get("PDF工具")
    if url:
        try:
            st, b, hd = http(url + "/api/v1/info/status")
            results.append({"item": "PDF工具-隧道门禁(无key)", "ok": st == 403, "detail": "HTTP %d" % st})
        except Exception as e:
            results.append({"item": "PDF工具-隧道门禁(无key)", "ok": False, "detail": str(e)[:80]})
        try:
            st, b, hd = http(url + "/api/v1/misc/compress-pdf", method="OPTIONS")
            results.append({"item": "PDF工具-隧道预检(OPTIONS)", "ok": st == 204,
                            "detail": "HTTP %d ACAO=%s" % (st, hd.get("Access-Control-Allow-Origin", ""))})
        except Exception as e:
            results.append({"item": "PDF工具-隧道预检(OPTIONS)", "ok": False, "detail": str(e)[:80]})
    else:
        for n in ("PDF工具-隧道门禁(无key)", "PDF工具-隧道预检(OPTIONS)"):
            results.append({"item": n, "ok": False, "detail": "地址文件失败，无法探测"})

    # ---- 6 个前端 ----
    for name, u in PAGES.items():
        try:
            st, b, hd = http(u)
            results.append({"item": name, "ok": st == 200, "detail": "HTTP %d" % st})
        except Exception as e:
            results.append({"item": name, "ok": False, "detail": str(e)[:80]})

    # ---- 有趣网站链接有效性 1 项：逐个探测 FUN_SITES，全部 200 才算 ok ----
    fun_parts, fun_ok = [], True
    for name, u in FUN_SITES.items():
        try:
            st, b, hd = http(u)
            if st == 200:
                one_ok, tag = True, "HTTP 200"
            elif is_cloudflare_challenge(st, b, hd):
                one_ok, tag = True, "HTTP 403（Cloudflare 挑战·站点存活）"
            else:
                one_ok, tag = False, "HTTP %d" % st
            fun_parts.append("%s %s" % (name, tag))
        except Exception as e:
            one_ok = False
            fun_parts.append("%s %s" % (name, type(e).__name__))
        fun_ok = fun_ok and one_ok
    results.append({"item": "有趣网站-链接有效性(%d)" % len(FUN_SITES),
                    "ok": fun_ok and len(FUN_SITES) > 0,
                    "detail": "；".join(fun_parts) if fun_parts else "清单为空"})

    total = len(results)
    good = sum(1 for r in results if r["ok"])
    return {"date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "summary": "%d/%d" % (good, total), "results": results, "source": "manual"}


def main():
    p = run()
    if "--json" in sys.argv:
        print(json.dumps(p, ensure_ascii=False, indent=2))
    else:
        print("手动探测  %s   %s" % (p["date"], p["summary"]))
        print("-" * 74)
        for r in p["results"]:
            print("%s  %-36s %s" % ("✓" if r["ok"] else "✗", r["item"], r["detail"]))
        print("-" * 74)
        print("异常 %d 项" % sum(1 for r in p["results"] if not r["ok"]))
    return 0 if p["summary"].split("/")[0] == p["summary"].split("/")[1] else 1


if __name__ == "__main__":
    sys.exit(main())
