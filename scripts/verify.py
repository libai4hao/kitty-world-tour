#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Kitty World Tour 回归校验脚本。

用法（在仓库根目录或任意目录执行均可）:
    python scripts/verify.py                 # 只跑校验，打印 PASS/FAIL 与摘要
    python scripts/verify.py --shots <目录>   # 同时把关键界面截图存到指定目录
    python scripts/verify.py --headed        # 有头模式，方便肉眼观察

依赖: Python 3.9+ 与 playwright（pip install playwright）。优先使用本机 Chrome，
没有则以 Playwright 自带 Chromium 兜底。脚本会自行起一个本地静态服务器并注入
固定种子的 Math.random，保证每次结果可复现；退出码 0 表示全部通过，1 表示存在失败项。
"""
from __future__ import annotations

import argparse
import functools
import http.server
import re
import socketserver
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "index.html"
README = ROOT / "README.md"

RESULTS: list[tuple[str, bool, str]] = []
# 进程内所有已启动的本地静态服务器，供 main 的 finally 统一回收（正常路径会自行关闭并移除）
SERVERS: list = []


def check(name: str, ok: bool, detail="") -> bool:
    ok = bool(ok)
    detail = "" if detail is None else str(detail)
    RESULTS.append((name, ok, detail))
    print(("PASS  " if ok else "FAIL  ") + name + (f"   [{detail}]" if detail else ""))
    return ok


def section(title: str) -> None:
    print(f"\n== {title} ==")


# --------------------------------------------------------------------------
# 1. 静态检查：不依赖浏览器，直接把文档/文案/常量断言在源码上
# --------------------------------------------------------------------------
def static_checks() -> None:
    section("静态检查")
    html = INDEX.read_text(encoding="utf-8")
    readme = README.read_text(encoding="utf-8")

    # 零外部依赖
    for pat, label in [
        (r"cdn\.tailwindcss\.com", "无 Tailwind Play CDN"),
        (r"fonts\.googleapis\.com|fonts\.gstatic\.com", "无 Google Fonts 外链"),
        (r"<script[^>]+\bsrc\s*=", "无外部脚本"),
        (r"<link[^>]+\bhref\s*=\s*[\"']https?://", "无外部样式/资源链接"),
        (r"@TAILWIND@", "无未替换的样式占位符"),
    ]:
        check(label, re.search(pat, html) is None)

    # 样式已内联编译
    m = re.search(r'<style id="tw-compiled">([\s\S]*?)</style>', html)
    css = m.group(1) if m else ""
    check("内联编译样式存在且体量正常", len(css) > 15000 and "display:none" in css, f"{len(css) / 1024:.1f} KB")

    # 国旗不依赖系统区域指示符 emoji
    regional = re.findall(r"[\U0001F1E6-\U0001F1FF]", html)
    check("源码不含区域指示符 emoji（Windows 会退化成字母）", not regional, f"{len(regional)} 处")

    # 旧文案清零
    for phrase in ["免费恢复", "免费草地打盹", "免费【草地打盹】"]:
        check(f"旧文案已清零：{phrase}", phrase not in html)

    # 分节注释 1..N 连续
    nums = re.findall(r"// ={10,}\s*(\d+)\.", html)
    check("分节注释编号从 1 连续递增", nums == [str(i) for i in range(1, len(nums) + 1)], ",".join(nums))

    # 关键常量
    for name, val in [
        ("PITY_LIMIT", 10),
        ("DAILY_MOOD_DECAY", 12),
        ("NAP_ENERGY_GAIN", 25),
        ("NAP_MOOD_COST", 3),
        ("BASE_WALK_COST", 15),
    ]:
        mm = re.search(rf"const {name}\s*=\s*(\d+)\s*;", html)
        check(f"常量 {name} = {val}", bool(mm) and int(mm.group(1)) == val, mm.group(1) if mm else "未找到")

    # 存档键：当前 v3 + 兼容 v1/v2
    check("存档键为 kitty_world_tour_v3 且保留 v1/v2 迁移",
          "kitty_world_tour_v3" in html and "kitty_world_tour_v2" in html and "kitty_world_tour_v1" in html)

    # 无障碍骨架
    for pat, label, minimum in [
        (r'role="dialog"', "弹窗 role=dialog", 4),
        (r'aria-modal="true"', "弹窗 aria-modal", 4),
        (r'aria-live=', "aria-live 播报区", 2),
        (r":focus-visible", ":focus-visible 焦点态", 1),
    ]:
        n = len(re.findall(pat, html))
        check(f"{label}（>= {minimum}）", n >= minimum, f"{n} 处")

    # README 与仓库/代码的一致性
    check("README 更新了样式重建命令", "node scripts/build-css.mjs" in readme)
    check("README 不再出现旧的保底口径", "直接补发" not in readme and "下一次漫步触发" not in readme)
    check("README 写明保底计数达到 10 时触发", "计数达到 10" in readme)
    table_paths = re.findall(r"^\|\s*`([^`]+)`\s*\|", readme, flags=re.M)
    missing = [p for p in table_paths if not (ROOT / p).exists()]
    check("README 文件结构表列出的路径都存在", not missing and len(table_paths) >= 4, ", ".join(table_paths))


# --------------------------------------------------------------------------
# 2. 运行时检查：Playwright 真实流程
# --------------------------------------------------------------------------
SEED_JS = """
(() => {
  let s = 0x2f6e2b1;
  Math.random = () => {
    s |= 0; s = (s + 0x6D2B79F5) | 0;
    let t = Math.imul(s ^ (s >>> 15), 1 | s);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
})();
"""


def browser_checks(headed: bool, shots_dir: Path | None) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # pragma: no cover
        print(f"\n无法导入 playwright：{exc}\n请先执行 pip install playwright")
        check("playwright 可用", False, str(exc))
        return

    shots_dir = shots_dir.resolve() if shots_dir else None
    if shots_dir:
        shots_dir.mkdir(parents=True, exist_ok=True)

    def shot(page, name: str) -> None:
        if shots_dir:
            page.screenshot(path=str(shots_dir / name), full_page=("full" in name))

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    handler = functools.partial(Quiet, directory=str(ROOT))
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}/index.html"
    SERVERS.append(httpd)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    console_msgs: list[tuple[str, str]] = []
    page_errors: list[str] = []
    requests: list[str] = []

    with sync_playwright() as p:
        browser = None
        for kw in ({"channel": "chrome"}, {}):
            try:
                browser = p.chromium.launch(headless=not headed, args=["--hide-scrollbars"], **kw)
                break
            except Exception:
                continue
        if browser is None:
            check("启动浏览器", False, "Chrome 与 Playwright Chromium 均不可用")
            return

        ctx = browser.new_context(
            viewport={"width": 1100, "height": 950},
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            accept_downloads=True,
        )
        ctx.add_init_script(SEED_JS)
        page = ctx.new_page()
        page.on("console", lambda msg: console_msgs.append((msg.type, msg.text[:300])))
        page.on("pageerror", lambda err: page_errors.append(str(err)[:500]))
        page.on("request", lambda req: requests.append(req.url))

        section("首屏与数据规模")
        page.goto(base_url, wait_until="networkidle")
        page.wait_for_timeout(500)
        shot(page, "01-home-full.png")
        init = page.evaluate(
            """() => ({
              perDest: DESTINATIONS.map(d => ({
                id: d.id,
                landmarks: d.landmarks.length,
                events: d.events.length,
                giftChoices: d.events.filter(e => e.choices.some(c => c.getSouvenir)).length,
                uniqueIds: new Set(d.events.map(e => e.id)).size === d.events.length,
              })),
              destCount: DESTINATIONS.length,
              totalEvents: TOTAL_EVENTS,
              totalLandmarks: TOTAL_LANDMARKS,
              totalSouvenirs: TOTAL_SOUVENIRS,
              weathers: WEATHERS.map(w => [w.id, w.costDelta, w.discoverDelta]),
              slots: SLOTS.slice(),
              flagSvgs: document.querySelectorAll('svg.flag-icon').length,
              regional: /[\\u{1F1E6}-\\u{1F1FF}]/u.test(document.body.innerText),
              energy: document.getElementById('stat-energy').textContent,
              time: document.getElementById('stat-time').textContent,
              weatherText: document.getElementById('stat-weather').textContent,
              exploreCostText: document.getElementById('btn-explore-cost').textContent,
              schemaVersion: state.schemaVersion,
              storageKeys: [STORAGE_KEY].concat(LEGACY_KEYS),
            })"""
        )
        check("8 个目的地", init["destCount"] == 8 and len(init["perDest"]) == 8, init["destCount"])
        check("每国 3 处景点，共 24 张明信片", all(d["landmarks"] == 3 for d in init["perDest"]) and init["totalLandmarks"] == 24, init["totalLandmarks"])
        check("每国 5 个奇遇且 id 唯一，共 40 个",
              all(d["events"] == 5 and d["uniqueIds"] for d in init["perDest"]) and init["totalEvents"] == 40, init["totalEvents"])
        check("每国恰有 1 个可获得纪念品的事件选项，共 8 件纪念品",
              all(d["giftChoices"] == 1 for d in init["perDest"]) and init["totalSouvenirs"] == 8,
              init["totalSouvenirs"])
        check("天气 5 种且数值与 README 一致",
              init["weathers"] == [["sunny", 0, 0], ["cloudy", 0, 0.03], ["rain", 3, 0.08], ["wind", 0, -0.08], ["snow", 5, 0.05]],
              init["weathers"])
        check("一天 4 个时段", init["slots"] == ["清晨", "上午", "午后", "傍晚"], init["slots"])
        check("国旗渲染为内联 SVG（>= 10 个），页面无区域指示符字母",
              init["flagSvgs"] >= 10 and init["regional"] is False, f"svg={init['flagSvgs']} regional={init['regional']}")
        check("首屏状态正确：体力 100/100、第 1 天清晨、晴朗",
              init["energy"] == "100/100" and init["time"] == "第 1 天 · 清晨" and "晴朗" in init["weatherText"],
              f"{init['energy']} / {init['time']} / {init['weatherText']}")
        check("初始漫步消耗文案为 -15 ⚡ · 1 时段（晴天）", "-15" in init["exploreCostText"] and "1 时段" in init["exploreCostText"], init["exploreCostText"])
        check("默认存档为 Schema v3", init["schemaVersion"] == 3 and init["storageKeys"][0] == "kitty_world_tour_v3", init["schemaVersion"])

        section("环球航线图与键盘可达性")
        page.click("button[onclick='openWorldMapModal()']")
        page.wait_for_timeout(450)
        shot(page, "02-map.png")
        mapinfo = page.evaluate(
            """() => {
              const nodes = [...document.querySelectorAll('#map-nodes-layer g.map-node')];
              const text = document.getElementById('modal-map').innerText;
              return {
                nodes: nodes.length,
                focusable: nodes.filter(n => n.getAttribute('tabindex') === '0').length,
                labels: document.querySelectorAll('#map-nodes-layer > g[aria-hidden]').length,
                hasUndefined: /undefined|NaN/.test(text),
              };
            }"""
        )
        check("地图有 8 个国家节点且全部可 Tab 聚焦", mapinfo["nodes"] == 8 and mapinfo["focusable"] == 8, mapinfo)
        check("地图标签齐全且无 undefined/NaN", mapinfo["labels"] == 8 and not mapinfo["hasUndefined"], mapinfo["labels"])
        page.evaluate("() => document.querySelector('g.map-node[aria-label^=\"前往法国\"]').focus()")
        page.keyboard.press("Enter")
        page.wait_for_timeout(450)
        kb = page.evaluate(
            "() => ({dest: state.currentDestId, mapHidden: document.getElementById('modal-map').classList.contains('hidden')})"
        )
        check("键盘 Enter 选中法国并关闭航线图", kb["dest"] == "france" and kb["mapHidden"], kb)
        page.evaluate("() => selectDestination('china')")
        page.wait_for_timeout(400)

        section("漫步循环：明信片 / 奇遇 / 资源结算")
        seen_postcard = seen_event = False
        walks = 0
        for _ in range(9):
            page.evaluate("() => commitState(s => { s.energy = 100; })")
            page.click("#btn-explore")
            page.wait_for_selector("#modal-postcard:not(.hidden), #modal-event:not(.hidden)", timeout=10000)
            page.wait_for_timeout(250)
            walks += 1
            if page.is_visible("#modal-postcard"):
                if not seen_postcard:
                    shot(page, "03-postcard.png")
                    art = page.evaluate(
                        "() => ({svg: !!document.querySelector('#pc-art-box svg'), nestedFlags: document.querySelectorAll('#pc-art-box svg svg').length, title: document.getElementById('pc-title').textContent})"
                    )
                    check("明信片弹窗使用 SVG 手绘插画且内嵌 SVG 国旗", art["svg"] and art["nestedFlags"] >= 1, art)
                seen_postcard = True
                page.click("#modal-postcard button")
            else:
                if not seen_event:
                    shot(page, "04-event.png")
                seen_event = True
                # 选第一个「可点且不带 getSouvenir」的选项：既避免漫步循环里意外拿到纪念品重置保底，
                # 也避免选中因金币不足（costCoins）而被禁用的按钮导致点击落空
                page.evaluate(
                    """() => {
                      const ev = window._activeEvent && window._activeEvent.ev;
                      const btns = [...document.querySelectorAll('#ev-choices button')];
                      let target = null;
                      if (ev) {
                        const idx = ev.choices.findIndex((c, k) => !c.getSouvenir && btns[k] && !btns[k].disabled);
                        if (idx >= 0) target = btns[idx];
                      }
                      if (target) target.click();
                    }"""
                )
                page.wait_for_selector("#modal-event #ev-outcome-box:not(.hidden) button", timeout=5000)
                page.click("#modal-event #ev-outcome-box button")
            page.wait_for_timeout(250)
            if seen_postcard and seen_event:
                break

        st = page.evaluate(
            """() => ({
              energy: state.energy, coins: state.coins, mood: state.mood,
              walks: state.totalWalks, pity: state.pity,
              seen: state.seenEvents.length, unlocked: state.unlockedLandmarks.length,
              souvenirs: state.collectedSouvenirs.slice(),
            })"""
        )
        check("漫步能同时产出明信片与奇遇事件（<= 9 次内）", seen_postcard and seen_event, f"walks={walks}")
        check("漫步计数与步数一致", st["walks"] == walks, f"{st['walks']} vs {walks}")
        check("资源保持在合法范围且至少解锁 1 张明信片 / 1 个奇遇",
              0 <= st["energy"] <= 100 and 0 <= st["mood"] <= 100 and st["coins"] >= 0 and st["unlocked"] >= 1 and st["seen"] >= 1, st)
        check("未获得纪念品时保底计数 == 已漫步次数（< 10）",
              st["souvenirs"] == [] and st["pity"] == min(10, st["walks"]) == walks, f"pity={st['pity']} walks={st['walks']}")

        section("旅行手账、导出与键盘关闭")
        # 顶栏「📮 0/24」按钮：键盘聚焦后按 Enter 打开手账
        collection_btn = 'button:has(#stat-landmarks)'
        page.locator(collection_btn).focus()
        page.keyboard.press("Enter")
        page.wait_for_timeout(450)
        collection_open = page.evaluate("() => !document.getElementById('modal-collection').classList.contains('hidden')")
        check("Enter 可打开旅行手账弹窗", collection_open)
        shot(page, "05-collection.png")
        export_info: dict = {}
        try:
            with page.expect_download(timeout=15000) as dl:
                page.click("#btn-export-journal")
            download = dl.value
            with tempfile.TemporaryDirectory() as td:
                target = Path(td) / download.suggested_filename
                download.save_as(str(target))
                data = target.read_bytes()
            if shots_dir:
                (shots_dir / "06-journal-export.png").write_bytes(data)
            export_info = {"name": download.suggested_filename, "size": len(data), "png": data[:8] == b"\x89PNG\r\n\x1a\n"}
        except Exception as exc:  # noqa: BLE001
            export_info = {"error": str(exc)[:300]}
        check("导出手账 PNG 文件名带本地日期且为有效 PNG",
              bool(re.fullmatch(r"kitty-world-tour-journal-\d{4}-\d{2}-\d{2}\.png", export_info.get("name", "")))
              and export_info.get("png") and export_info.get("size", 0) > 100_000, export_info)
        page.keyboard.press("Escape")
        page.wait_for_timeout(350)
        esc = page.evaluate(
            "() => ({hidden: document.getElementById('modal-collection').classList.contains('hidden'), restored: !!(document.activeElement && document.activeElement.contains(document.getElementById('stat-landmarks')))})"
        )
        check("Esc 关闭弹窗并把焦点归还给触发按钮", esc["hidden"] and esc["restored"], esc)

        section("美食与打盹数值")
        meal = page.evaluate(
            """() => {
              commitState(s => { s.coins = 50; s.energy = 10; s.mood = 50; s.slot = 0; s.day = 1; });
              eatLocalFood();
              return { coins: state.coins, energy: state.energy, mood: state.mood, slot: state.slot, day: state.day };
            }"""
        )
        check("美食：-12 金币、体力回满、+12 心情、耗 1 时段",
              meal == {"coins": 38, "energy": 100, "mood": 62, "slot": 1, "day": 1}, meal)
        page.wait_for_timeout(800)  # 等 eatLocalFood 的 700ms 忙碌锁释放
        nap = page.evaluate(
            """() => {
              commitState(s => { s.energy = 30; s.mood = 60; s.slot = 1; s.day = 1; });
              freeNap();
              return new Promise(res => setTimeout(() => res({
                energy: state.energy, mood: state.mood, slot: state.slot, day: state.day, coins: state.coins,
              }), 1400));
            }"""
        )
        check("打盹：+25 体力、-3 心情、耗 1 时段、不花金币、未跨天",
              nap == {"energy": 55, "mood": 57, "slot": 2, "day": 1, "coins": 38}, nap)

        section("天气对漫步路费的影响")
        weather = page.evaluate(
            """() => {
              const read = id => {
                commitState(s => { s.weatherId = id; });
                return { cost: getWalkCost(), text: document.getElementById('btn-explore-cost').textContent };
              };
              const sunny = read('sunny'), rain = read('rain'), snow = read('snow');
              commitState(s => { s.weatherId = 'sunny'; });
              return { sunny, rain, snow };
            }"""
        )
        check("晴天 15 / 细雨 18 / 飘雪 20 体力，且按钮文案同步刷新",
              weather["sunny"]["cost"] == 15 and weather["rain"]["cost"] == 18 and weather["snow"]["cost"] == 20
              and "-15" in weather["sunny"]["text"] and "-18" in weather["rain"]["text"] and "-20" in weather["snow"]["text"],
              weather)

        section("时段 / 跨天结算")
        roll = page.evaluate(
            """() => {
              commitState(s => { s.energy = 40; s.mood = 70; s.slot = 3; s.day = 3; });
              freeNap();
              return new Promise(res => setTimeout(() => res({
                day: state.day, slot: state.slot, mood: state.mood, energy: state.energy,
                time: document.getElementById('stat-time').textContent,
                weather: document.getElementById('stat-weather').textContent,
              }), 1500));
            }"""
        )
        check("末时段打盹触发跨天：心情 70 - 3(打盹) - 12(日衰减) = 55，体力 40 + 25 + 20 = 85",
              roll["day"] == 4 and roll["slot"] == 0 and roll["mood"] == 55 and roll["energy"] == 85,
              roll)
        check("跨天后时段文案刷新为第 4 天清晨", "第 4 天" in roll["time"] and "清晨" in roll["time"] and roll["weather"].strip(), roll["time"])

        section("纪念品保底（真实第 10 次漫步边界）")
        # 先让小猫从中国出发、保底计数 9：下一次（第 10 次）漫步就应触发礼盒
        page.evaluate("() => commitState(s => { s.pity = 9; s.collectedSouvenirs = []; s.energy = 100; s.mood = 90; s.currentDestId = 'china'; })")
        page.click("#btn-explore")
        page.wait_for_selector("#modal-event:not(.hidden)", timeout=10000)
        page.wait_for_timeout(250)
        pity_modal = page.evaluate(
            "() => ({title: document.getElementById('ev-title').textContent, pity: state.pity, souvenirs: state.collectedSouvenirs.slice()})"
        )
        check("保底在计数达 10 的当次（第 10 次）漫步触发礼盒，而不是第 11 次",
              pity_modal["title"] == "十步一遇的纪念礼盒" and pity_modal["pity"] == 10 and pity_modal["souvenirs"] == [], pity_modal)
        page.click("#ev-choices button:not([disabled])")
        page.wait_for_timeout(250)
        pity_result = page.evaluate("() => ({souvenirs: state.collectedSouvenirs.slice(), pity: state.pity})")
        check("点选「拆开礼盒」获得当前国纪念品并把保底计数清零",
              pity_result["souvenirs"] == ["sv_cn"] and pity_result["pity"] == 0, pity_result)
        page.click("#modal-event #ev-outcome-box button")
        page.wait_for_timeout(200)

        # 当前国纪念品已拥有时，保底计数保持 10 不触发、不消耗
        suppressed = page.evaluate(
            """() => {
              commitState(s => { s.pity = 10; s.collectedSouvenirs = ['sv_cn']; s.currentDestId = 'china'; s.energy = 100; s.mood = 90; });
              resolveExploration(getCurrentDest(), { wasTired: false, newDay: false, weather: getWeather() });
              const title = document.getElementById('ev-title').textContent;
              const isGift = !document.getElementById('modal-event').classList.contains('hidden') && title === '十步一遇的纪念礼盒';
              if (!document.getElementById('modal-event').classList.contains('hidden')) closeEventModal();
              if (!document.getElementById('modal-postcard').classList.contains('hidden')) closeModal('modal-postcard');
              return { isGift, pity: state.pity };
            }"""
        )
        check("当前国纪念品已拥有时不触发保底，计数保留在 10", (not suppressed["isGift"]) and suppressed["pity"] == 10, suppressed)

        section("奇遇抽取：优先未见")
        unseen = page.evaluate(
            """() => {
              commitState(s => {
                s.seenEvents = []; s.pity = 0; s.currentDestId = 'china';
                s.unlockedLandmarks = []; s.energy = 100; s.mood = 90;
              });
              const dest = getCurrentDest();
              const orig = Math.random;
              Math.random = () => 0.999; // 0.999 > 发现率上限 0.95，必定走奇遇分支
              const ids = [];
              try {
                for (let i = 0; i < 6; i++) {
                  resolveExploration(dest, { wasTired: false, newDay: false, weather: getWeather() });
                  ids.push(window._activeEvent && window._activeEvent.ev ? window._activeEvent.ev.id : null);
                  if (!document.getElementById('modal-event').classList.contains('hidden')) closeEventModal();
                }
              } finally {
                Math.random = orig;
              }
              return {
                ids,
                seenCount: state.seenEvents.length,
                eventCount: dest.events.length,
                eventIds: dest.events.map(e => e.id),
              };
            }"""
        )
        first_five = unseen["ids"][:5]
        check("同一目的地连续 6 次奇遇：前 5 次各不相同且覆盖全部 5 个事件，第 6 次才允许复读，已见记录同步为 5",
              len(set(first_five)) == 5 and sorted(first_five) == sorted(unseen["eventIds"])
              and unseen["ids"][5] in set(first_five) and unseen["seenCount"] == 5,
              unseen)

        section("渲染性能与移动端")
        perf = page.evaluate(
            """() => {
              const node = document.querySelector('#layer-near path');
              commitState(s => { s.coins += 1; });
              return { sameDomNodeAfterCommit: node === document.querySelector('#layer-near path') };
            }"""
        )
        check("commitState 不再重建五层景深 SVG", perf["sameDomNodeAfterCommit"], perf)

        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_timeout(400)
        shot(page, "07-mobile-full.png")
        mobile = page.evaluate("() => ({overflowX: document.documentElement.scrollWidth > window.innerWidth})")
        check("390px 移动端无横向溢出", mobile["overflowX"] is False, mobile)

        section("存档迁移（v1 / v2 -> v3）")
        mig_ctx = browser.new_context(viewport={"width": 900, "height": 700}, locale="zh-CN")
        mig_page = mig_ctx.new_page()
        mig_page.goto(base_url, wait_until="networkidle")
        mig_page.wait_for_timeout(300)
        mig_page.evaluate(
            """() => {
              localStorage.clear();
              localStorage.setItem('kitty_world_tour_v1', JSON.stringify({
                energy: 42, mood: 66, coins: 33, currentDestId: 'japan',
                soundEnabled: false, unlockedLandmarks: ['not_a_real_id'],
              }));
            }"""
        )
        mig_page.reload(wait_until="networkidle")
        mig_page.wait_for_timeout(300)
        v1 = mig_page.evaluate(
            """() => ({
              energy: state.energy, mood: state.mood, coins: state.coins, dest: state.currentDestId,
              sound: state.soundEnabled, unlocked: state.unlockedLandmarks.slice(), seen: state.seenEvents.length,
              pity: state.pity, day: state.day, slot: state.slot, weather: state.weatherId, walks: state.totalWalks,
              version: state.schemaVersion, written: !!localStorage.getItem('kitty_world_tour_v3'),
            })"""
        )
        check("v1 存档迁移：保留有效字段、回填 v3 新字段、过滤非法景点 id 并写入 v3",
              v1 == {"energy": 42, "mood": 66, "coins": 33, "dest": "japan", "sound": False, "unlocked": [], "seen": 0,
                     "pity": 0, "day": 1, "slot": 0, "weather": "sunny", "walks": 0, "version": 3, "written": True}, v1)

        valid_lm = mig_page.evaluate("() => DESTINATIONS[0].landmarks[0].id")
        mig_page.evaluate(
            """(lm) => {
              localStorage.clear();
              localStorage.setItem('kitty_world_tour_v2', JSON.stringify({
                energy: 999, mood: -5, coins: -1, currentDestId: 'atlantis',
                unlockedLandmarks: [lm, 'fake', lm],
                collectedSouvenirs: ['sv_cn', 'fake', 'sv_cn'],
                seenEvents: ['fake_event'],
                pity: 99, weatherId: 'storm', day: 0, slot: 9,
              }));
            }""",
            valid_lm,
        )
        mig_page.reload(wait_until="networkidle")
        mig_page.wait_for_timeout(300)
        v2 = mig_page.evaluate(
            """() => ({
              energy: state.energy, mood: state.mood, coins: state.coins, dest: state.currentDestId,
              unlocked: state.unlockedLandmarks.slice(), souvenirs: state.collectedSouvenirs.slice(),
              seen: state.seenEvents.slice(), pity: state.pity, weather: state.weatherId, day: state.day, slot: state.slot,
            })"""
        )
        check("v2 存档迁移：数值夹取、非法/重复 id 过滤、旧版新增字段重置（保底 0 / 第 1 天清晨 / 晴朗 / 步数 0）",
              v2 == {"energy": 100, "mood": 0, "coins": 0, "dest": "china", "unlocked": [valid_lm], "souvenirs": ["sv_cn"],
                     "seen": [], "pity": 0, "weather": "sunny", "day": 1, "slot": 0}, v2)

        mig_page.evaluate(
            """() => {
              localStorage.clear();
              localStorage.setItem('kitty_world_tour_v3', '{bad json');
              localStorage.setItem('kitty_world_tour_v1', JSON.stringify({ coins: 66 }));
            }"""
        )
        mig_page.reload(wait_until="networkidle")
        mig_page.wait_for_timeout(300)
        v3_bad = mig_page.evaluate("() => ({coins: state.coins, version: state.schemaVersion})")
        mig_ctx.close()
        check("v3 存档损坏时回退读取旧键 v1 并重建 v3", v3_bad == {"coins": 66, "version": 3}, v3_bad)

        section("file:// 直接打开与存档重载")
        fpage = ctx.new_page()
        ferrs: list[str] = []
        fpage.on("pageerror", lambda err: ferrs.append(str(err)[:300]))
        fpage.goto(INDEX.as_uri(), wait_until="load")
        fpage.wait_for_timeout(450)
        f_init = fpage.evaluate(
            "() => ({title: document.title, svg: document.querySelectorAll('svg.flag-icon').length, energy: document.getElementById('stat-energy').textContent})"
        )
        fpage.evaluate("() => commitState(s => { s.coins = 77; })")
        fpage.reload(wait_until="load")
        fpage.wait_for_timeout(350)
        f_reload = fpage.evaluate("() => ({coins: state.coins, version: state.schemaVersion})")
        fpage.close()
        check("file:// 直接打开可运行（标题、国旗、首屏状态正常；金币改 77 后重载读回）",
              "Kitty World Tour" in f_init["title"] and f_init["svg"] >= 10 and f_init["energy"] == "100/100"
              and f_reload == {"coins": 77, "version": 3} and not ferrs,
              {"init": f_init, "reload": f_reload, "errs": ferrs[:2]})

        section("运行期清洁度")
        external = [u for u in requests if not u.startswith(f"http://127.0.0.1:{port}")]
        bad_console = [m for m in console_msgs if m[0] in ("error", "warning")]
        check("页面仅请求自身 index.html，零外部请求", len(requests) == 1 and not external, f"{len(requests)} 个请求")
        check("控制台 0 错误 0 警告", not bad_console, bad_console[:3])
        check("无未捕获 JS 异常", not page_errors, page_errors[:3])

        browser.close()

    httpd.shutdown()
    httpd.server_close()
    if httpd in SERVERS:
        SERVERS.remove(httpd)


def main() -> int:
    ap = argparse.ArgumentParser(description="Kitty World Tour 回归校验")
    ap.add_argument("--shots", metavar="DIR", help="把关键界面截图保存到该目录")
    ap.add_argument("--headed", action="store_true", help="有头模式运行浏览器")
    args = ap.parse_args()

    static_checks()
    try:
        browser_checks(args.headed, Path(args.shots) if args.shots else None)
    except Exception as exc:  # noqa: BLE001 —— 浏览器流程中途断掉也记为失败项而不是直接抛出
        check("浏览器流程完整执行", False, f"{type(exc).__name__}: {str(exc).splitlines()[0][:200]}")
    finally:
        # 异常路径下兜底回收本地静态服务器（正常路径 browser_checks 已关闭并移出列表）
        for srv in list(SERVERS):
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        SERVERS.clear()

    failed = [r for r in RESULTS if not r[1]]
    print("\n" + "=" * 56)
    print(f"共 {len(RESULTS)} 项：通过 {len(RESULTS) - len(failed)}，失败 {len(failed)}")
    for name, _, detail in failed:
        print(f"  FAIL  {name}  [{detail}]")
    print("=" * 56)
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())