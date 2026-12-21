#!/usr/bin/env python3
"""Record a live session in a GLEN app, following a tutorial script.

    python3 animation/tutorial/record_session.py animation/tutorial/tutorial.json OUT

The browser drives the real app: it clicks the panel, turns layers on, moves
sliders, zooms with the mouse wheel and types questions to the chat agent, whose
answers come live from the app's LLM and MCP server. Chrome's screencast saves
each painted frame with its time (OUT/frames/*.jpg, OUT/frames.json), and the
script logs a mark at each named step and at the start and end of every agent
answer (OUT/events.json). compose.py then cuts the film from these: it speeds
up the time the agent spends working and adds the captions.

The page is not changed except for a drawn mouse pointer, since a headless
browser shows none. The recorder reads the map's zoom and projects coordinates
to pixels through MapLibre, which an init script finds when the app adds its
first control; every camera move is still a mouse wheel or click.

A GPU node passes its browser flags in RECORD_CHROME, as for record.py.
"""
import asyncio
import base64
import calendar
import datetime
import json
import math
import os
import re
import sys
import time
from pathlib import Path

from playwright.async_api import async_playwright

CHROME_ARGS = ["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
               "--ignore-gpu-blocklist"]
CHROME = json.loads(os.environ.get("RECORD_CHROME") or "{}")
AGENT_TIMEOUT = 900  # seconds for one answer
QUALITY = int(os.environ.get("SCREENCAST_QUALITY", 90))

INIT_JS = r"""
(() => {
  // Find the MapLibre map when the app adds its first control.
  const hook = (lib) => {
    const add = lib.Map.prototype.addControl;
    lib.Map.prototype.addControl = function (...a) { window.__demoMap = window.__demoMap || this; return add.apply(this, a); };
  };
  let lib;
  Object.defineProperty(window, 'maplibregl', {
    configurable: true,
    get() { return lib; },
    set(v) { lib = v; try { hook(v); } catch (e) {} },
  });
  // The animated layers, so a clock step can set their date with the layer's own
  // setTime: each binds its frame callback, _tick, to itself.
  window.__anims = [];
  const bind = Function.prototype.bind;
  Function.prototype.bind = function (t, ...a) {
    if (this.name === '_tick' && t && typeof t.setTime === 'function' && !window.__anims.includes(t)) window.__anims.push(t);
    return bind.call(this, t, ...a);
  };
  // Slow motion: animation callbacks get a clock that runs at __timeRate, so
  // the migrations slow down with the camera while a flight is recorded slowly
  // and compose.py plays it back at speed. MapLibre's own easing uses
  // performance.now and is not affected.
  window.__timeRate = 1;
  const raf = window.requestAnimationFrame.bind(window);
  let vNow = null, rNow = null;
  window.requestAnimationFrame = (cb) => raf((now) => {
    if (rNow === null) { rNow = now; vNow = now; }
    if (now > rNow) { vNow += (now - rNow) * window.__timeRate + (window.__timeJump || 0); window.__timeJump = 0; rNow = now; }
    cb(vNow);
  });
  // The STAC imagery layer, so an imagery_follow take can step its dates with
  // the layer's own setTime: GLEN keeps no global for it, so this catches the
  // first object given a 'searched' property that also has setTime.
  Object.defineProperty(Object.prototype, 'searched', {
    configurable: true,
    set(v) {
      if (this && typeof this.setTime === 'function' && this.api && this.collection && !window.__imagery) window.__imagery = this;
      Object.defineProperty(this, 'searched', { value: v, writable: true, configurable: true, enumerable: true });
    },
  });
  // A drawn pointer, since headless Chrome shows none.
  const draw = () => {
    if (document.getElementById('demo-cursor')) return;
    const c = document.createElement('div');
    c.id = 'demo-cursor';
    c.innerHTML = '<svg width="28" height="28" viewBox="0 0 24 24"><path d="M4 2 L4 19 L8.5 15 L11.5 22 L14.5 20.8 L11.6 14 L18 14 Z" fill="#fff" stroke="#111" stroke-width="1.4" stroke-linejoin="round"/></svg>';
    Object.assign(c.style, {position: 'fixed', left: '-40px', top: '-40px', zIndex: 2147483647,
      pointerEvents: 'none', transform: 'translate(-4px,-2px)', filter: 'drop-shadow(0 1px 2px rgba(0,0,0,.5))'});
    document.documentElement.appendChild(c);
    const ring = document.createElement('div');
    ring.id = 'demo-ring';
    Object.assign(ring.style, {position: 'fixed', width: '34px', height: '34px', borderRadius: '50%',
      border: '3px solid rgba(255,214,90,.95)', pointerEvents: 'none', zIndex: 2147483646,
      transform: 'translate(-50%,-50%) scale(.3)', opacity: 0, transition: 'transform .35s ease-out, opacity .35s ease-out'});
    document.documentElement.appendChild(ring);
    addEventListener('mousemove', e => { c.style.left = e.clientX + 'px'; c.style.top = e.clientY + 'px'; }, true);
    addEventListener('mousedown', e => {
      ring.style.transition = 'none'; ring.style.left = e.clientX + 'px'; ring.style.top = e.clientY + 'px';
      ring.style.opacity = 1; ring.style.transform = 'translate(-50%,-50%) scale(.3)';
      requestAnimationFrame(() => { ring.style.transition = 'transform .45s ease-out, opacity .45s ease-out';
        ring.style.transform = 'translate(-50%,-50%) scale(1.4)'; ring.style.opacity = 0; });
    }, true);
  };
  document.addEventListener('DOMContentLoaded', draw);
})();
"""

SEND_IDLE = "(document.querySelector('#chat-send')?.textContent||'').trim() === 'Send'"


class Session:
    def __init__(self, page, out):
        self.page, self.out = page, out
        self.events, self.frames = [], []
        self.mouse = (960, 540)
        self.thin = 0  # while the agent works, keep at most one frame per this many seconds

    def mark(self, name, t=None, **kw):
        self.events.append({"t": t or time.time(), "name": name, **kw})
        print(f"{time.strftime('%H:%M:%S')} {name} {kw or ''}", flush=True)

    async def start_screencast(self):
        self.cdp = await self.page.context.new_cdp_session(self.page)
        (self.out / "frames").mkdir(parents=True, exist_ok=True)

        async def on_frame(p):
            t = p["metadata"]["timestamp"]
            if self.thin and self.frames and t - self.frames[-1]["t"] < self.thin:
                try:
                    await self.cdp.send("Page.screencastFrameAck", {"sessionId": p["sessionId"]})
                except Exception:
                    pass
                return
            n = len(self.frames)
            name = f"{n:06d}.jpg"
            (self.out / "frames" / name).write_bytes(base64.b64decode(p["data"]))
            self.frames.append({"t": t, "f": name})
            try:
                await self.cdp.send("Page.screencastFrameAck", {"sessionId": p["sessionId"]})
            except Exception:
                pass

        self.cdp.on("Page.screencastFrame", lambda p: asyncio.ensure_future(on_frame(p)))
        await self.cdp.send("Page.startScreencast", {"format": "jpeg", "quality": QUALITY,
                                                      "maxWidth": 1920, "maxHeight": 1080, "everyNthFrame": 1})

    async def stop_screencast(self):
        await self.cdp.send("Page.stopScreencast")
        await asyncio.sleep(0.5)

    # ---- pointer ----

    async def move(self, x, y, s=None):
        x0, y0 = self.mouse
        d = math.hypot(x - x0, y - y0)
        s = s if s is not None else min(1.0, 0.25 + d / 2400)
        n = max(2, int(s * 60))
        for i in range(1, n + 1):
            u = i / n
            e = u * u * (3 - 2 * u)  # ease in and out
            await self.page.mouse.move(x0 + (x - x0) * e, y0 + (y - y0) * e)
            await asyncio.sleep(s / n)
        self.mouse = (x, y)

    async def centre(self, sel):
        loc = self.page.locator(sel).first
        await loc.scroll_into_view_if_needed()
        await asyncio.sleep(0.3)
        b = await loc.bounding_box()
        return b["x"] + b["width"] / 2, b["y"] + b["height"] / 2

    async def click(self, sel):
        # Open the sidebar tab that holds the element, as a user would.
        pane = await self.page.evaluate("""s => { const e = document.querySelector(s);
            return e?.closest('#sidebar-layers-pane') ? 'layers' : e?.closest('#chat-messages, #chat-input-container') ? 'chat' : null; }""", sel)
        if pane and not sel.startswith('.sidebar-tab'):
            await self.ensure_tab(pane)
        x, y = await self.centre(sel)
        await self.move(x, y)
        await asyncio.sleep(0.2)
        await self.page.mouse.click(x, y)
        await asyncio.sleep(0.3)

    async def project(self, lnglat):
        return await self.page.evaluate("""([lng, lat]) => {
            const m = window.__demoMap, p = m.project([lng, lat]), r = m.getContainer().getBoundingClientRect();
            return [r.left + p.x, r.top + p.y];
        }""", lnglat)

    # ---- steps ----

    async def do_wait(self, st):
        await asyncio.sleep(st["s"])

    async def do_click(self, st):
        """Click an element; an optional click is skipped when the element is not on screen."""
        if st.get("optional") and not await self.page.locator(st["sel"]).first.is_visible():
            self.mark(f"skipped:{st['sel']}")
            return
        await self.click(st["sel"])

    async def do_toggle(self, st):
        """Turn a layer on or off from the View tab, opening its group first."""
        await self.ensure_tab("layers")
        sel = f'input[id^="toggle-"][id*="{st["match"]}"]'
        if not await self.page.locator(sel).count():
            self.mark(f"missing:{st['match']}")
            return
        if "on" in st and await self.page.locator(sel).first.is_checked() == st["on"]:
            return
        group = self.page.locator(f'details:has({sel})').first
        if await group.count() and not await group.evaluate("d => d.open"):
            await self.click_handle(group.locator("summary").first)
            await asyncio.sleep(0.6)
        label = self.page.locator(f'label:has({sel})').first
        await self.click_handle(label)

    async def do_paint(self, st):
        """Set paint properties on a map layer, for legibility on video (not an app change)."""
        await self.page.evaluate("""st => { const m = window.__demoMap;
            for (const [k, v] of Object.entries(st.paint)) if (m.getLayer(st.layer)) m.setPaintProperty(st.layer, k, v); }""", st)

    async def click_handle(self, loc):
        await loc.scroll_into_view_if_needed()
        await asyncio.sleep(0.3)
        b = await loc.bounding_box()
        x, y = b["x"] + min(b["width"] / 2, 14), b["y"] + b["height"] / 2
        await self.move(x, y)
        await asyncio.sleep(0.2)
        await self.page.mouse.click(x, y)
        await asyncio.sleep(0.3)

    async def ensure_tab(self, tab):
        if not await self.page.evaluate(f"document.querySelector('.sidebar-tab[data-tab={tab}]').getAttribute('aria-selected') === 'true'"):
            await self.click(f".sidebar-tab[data-tab={tab}]")
            await asyncio.sleep(0.6)

    async def do_tab(self, st):
        """Open a sidebar tab, unless it is already open."""
        await self.ensure_tab(st["tab"])

    async def do_wheel(self, st):
        """Zoom with the mouse wheel about a point until the map reaches a zoom."""
        x, y = await self.project(st["at"])
        await self.move(x, y)
        z0 = await self.page.evaluate("window.__demoMap.getZoom()")
        z1, t0 = st["zoom"], time.time()
        while True:
            u = min(1.0, (time.time() - t0) / st["s"])
            want = z0 + (z1 - z0) * u * u * (3 - 2 * u)
            z = await self.page.evaluate("window.__demoMap.getZoom()")
            dy = max(-240, min(240, -(want - z) * 180))
            if abs(dy) > 2:
                # Keep the pointer on the target: over terrain a wheel zoom drifts from it.
                px, py = await self.project(st["at"])
                if abs(px - self.mouse[0]) + abs(py - self.mouse[1]) > 3:
                    await self.page.mouse.move(px, py)
                    self.mouse = (px, py)
                await self.page.mouse.wheel(0, dy)
            if u >= 1 and abs(z1 - z) < 0.05:
                break
            if time.time() - t0 > st["s"] + 4:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.4)
        # Off the map, so no feature tooltip stays open under the pointer.
        await self.move(1700, 300 if self.mouse[1] > 540 else 760)

    async def do_slide(self, st):
        """Drag a handle of the agent's slider to a value, moving the pointer along with it."""
        await self.ensure_tab("layers")
        inputs = self.page.locator(".reactive-controls input[type=range]")
        await inputs.first.wait_for(timeout=10000)
        h = inputs.nth(st.get("handle", 0))
        await h.scroll_into_view_if_needed()
        b = await h.bounding_box()
        lo, hi, v0 = await h.evaluate("e => [+e.min, +e.max, +e.value]")
        px = lambda v: b["x"] + 8 + (b["width"] - 16) * (v - lo) / (hi - lo)
        cy = b["y"] + b["height"] / 2
        await self.move(px(v0), cy)
        await self.page.mouse.down()
        n = max(4, int(st["s"] * 30))
        for i in range(1, n + 1):
            u = i / n
            v = round(v0 + (st["to"] - v0) * u * u * (3 - 2 * u))
            await h.evaluate("(e, v) => { e.value = v; e.dispatchEvent(new Event('input', {bubbles: true})); }", v)
            await self.page.mouse.move(px(v), cy)
            await asyncio.sleep(st["s"] / n)
        await self.page.mouse.up()
        self.mouse = (px(st["to"]), cy)
        await h.evaluate("e => e.dispatchEvent(new Event('change', {bubbles: true}))")

    async def do_ask(self, st):
        """Type a question to the agent and wait for its answer."""
        await self.ensure_tab("chat")
        await self.click("#chat-input")
        for _ in range(AGENT_TIMEOUT // 2):
            if await self.page.evaluate(SEND_IDLE):
                break
            await asyncio.sleep(2)
        await self.page.keyboard.type(st["text"], delay=32)
        await asyncio.sleep(0.6)
        self.mark(f"ask:{st['name']}", text=st["text"])
        await self.page.keyboard.press("Enter")
        t0 = time.time()
        await asyncio.sleep(2.0)
        self.thin = 0.25  # compose.py plays the wait much faster than real time
        await asyncio.sleep(2)
        idle_since = None
        while time.time() - t0 < AGENT_TIMEOUT:
            idle = await self.page.evaluate(SEND_IDLE)
            idle_since = (idle_since or time.time()) if idle else None
            self.thin = 0 if idle else 0.25
            if idle_since and time.time() - idle_since > 3:
                break
            await asyncio.sleep(0.5)
        else:
            self.mark(f"timeout:{st['name']}")
        self.thin = 0
        # The answer ended when the agent went idle, not when the wait confirmed it.
        t1 = idle_since or time.time()
        self.mark(f"done:{st['name']}", t=t1, seconds=round(t1 - t0, 1))

    async def do_read(self, st):
        """Scroll the chat from the question to the end of the answer, at reading pace."""
        await self.ensure_tab("chat")
        box = self.page.locator("#chat-messages")
        b = await box.bounding_box()
        await self.move(b["x"] + b["width"] * 0.6, b["y"] + b["height"] * 0.55)
        top = await box.evaluate("""m => {
            const q = [...m.querySelectorAll('*')].filter(e => e.offsetParent && /user/.test(e.className)).pop();
            return q ? q.offsetTop - m.offsetTop - 12 : m.scrollTop; }""")
        end = await box.evaluate("m => m.scrollHeight - m.clientHeight")
        await box.evaluate("(m, y) => m.scrollTo({top: y})", top)
        await asyncio.sleep(st.get("hold", 0))
        n = max(2, int(st["s"] * 30))
        for i in range(1, n + 1):
            u = i / n
            await box.evaluate("(m, y) => m.scrollTop = y", top + (end - top) * u * u * (3 - 2 * u))
            await asyncio.sleep(st["s"] / n)
        await asyncio.sleep(st.get("hold_end", 0))

    async def do_fly(self, st):
        """Fly the camera through keyframes, as a pilot would.

        ANIM sets how fast the migrations play during the flight, as a multiple
        of their normal speed in the film: below 1 the herd keeps pace with a
        camera following it, above 1 a season passes quickly.

        The flight is recorded SLOW times slower than it plays, with the page's
        animations slowed to match, so the film gets SLOW times the frames and the
        tiles have time to load; compose.py speeds the stretch back up. The camera
        follows a Catmull-Rom curve through the keyframes, eased at both ends. The
        pointer is hidden while the camera moves."""
        k = st.get("slow", 1)
        anim = st.get("anim", 1)  # the migrations' speed in the film, as a multiple of normal
        await self.page.evaluate("() => { const c = document.getElementById('demo-cursor'); if (c) c.style.opacity = 0; }")
        self.mark(f"slow:{st['name']}", factor=k)
        await self.page.evaluate("""async ([keys, secs, k, anim]) => {
            const m = window.__demoMap;
            window.__timeRate = anim / k;
            const ease = u => u * u * u * (u * (u * 6 - 15) + 10);
            const merc = ([lng, lat]) => [lng / 360 + 0.5, 0.5 - Math.log(Math.tan(Math.PI / 4 + lat * Math.PI / 360)) / (2 * Math.PI)];
            const unmerc = ([x, y]) => [(x - 0.5) * 360, 360 / Math.PI * Math.atan(Math.exp((0.5 - y) * 2 * Math.PI)) - 90];
            // A null keyframe is the camera as it is.
            const here = { center: m.getCenter().toArray(), zoom: m.getZoom(), pitch: m.getPitch(), bearing: m.getBearing() };
            const ch = keys.map(c => c || here).map(c => { const [x, y] = merc(c.center); return [x, y, c.zoom, c.pitch || 0, c.bearing || 0]; });
            const at = (u) => {
                const n = ch.length - 1, f = ease(u) * n, i = Math.min(Math.floor(f), n - 1), w = f - i;
                const p = [ch[Math.max(i - 1, 0)], ch[i], ch[i + 1], ch[Math.min(i + 2, n)]];
                return p[1].map((_, j) => { const [a, b, c, d] = p.map(q => q[j]);
                    return 0.5 * (2 * b + (c - a) * w + (2 * a - 5 * b + 4 * c - d) * w * w + (3 * b - a - 3 * c + d) * w ** 3); });
            };
            const T = secs * k * 1000, t0 = performance.now();
            await new Promise(done => {
                const step = () => {
                    const u = Math.min(1, (performance.now() - t0) / T), v = at(u);
                    m.jumpTo({ center: unmerc([v[0], v[1]]), zoom: v[2], pitch: v[3], bearing: v[4] });
                    if (u < 1) requestAnimationFrame(step); else done();
                };
                requestAnimationFrame(step);
            });
            window.__timeRate = 1;
        }""", [st["keys"], st["s"], k, anim])
        self.mark(f"slowend:{st['name']}")
        await self.page.evaluate("() => { const c = document.getElementById('demo-cursor'); if (c) c.style.opacity = 1; }")

    async def do_clock(self, st):
        """Set the animated layers' seasonal clock to a date (MM-DD).

        The app has no date control for the reader, so this calls each layer's
        own setTime, the method the agent's set_time tool uses. Without it, it
        advances the clock the animation callbacks see, as if time had passed."""
        shown = await self.page.evaluate("""() => [...document.querySelectorAll('.anim-controls .anim-time')]
            .map(e => e.textContent.trim()).find(Boolean) || ''""")
        n = await self.page.evaluate("d => { for (const a of window.__anims) a.setTime({date: d}); return window.__anims.length; }", st["date"])
        if n:
            await asyncio.sleep(0.3)
            self.mark("clock", shown=shown, to=st["date"], layers=n)
            return
        try:
            now = time.strptime(f"{shown} 2001", "%d %b %Y").tm_yday
        except ValueError:
            self.mark("clock:unread", shown=shown)
            return
        want = time.strptime(f"2001-{st['date']}", "%Y-%m-%d").tm_yday
        days = (want - now) % 365
        await self.page.evaluate("ms => { window.__timeJump = ms; }", days / 365 * st.get("cycle_seconds", 120) * 1000)
        await asyncio.sleep(0.5)
        self.mark("clock", shown=shown, to=st["date"], days=days)

    async def do_jump(self, st):
        """Set the camera at once: for the setup before recording starts."""
        await self.page.evaluate("c => window.__demoMap.jumpTo(c)", st["camera"])

    async def do_sidebar(self, st):
        """Show or hide the sidebar with its own buttons."""
        if st["show"]:
            await self.click("#sidebar-show-btn")
        else:
            await self.click("#sidebar-hide")
        await asyncio.sleep(0.8)

    async def do_info(self, st):
        """Open (or close) the ⓘ details under a layer's row."""
        await self.ensure_tab("layers")
        sel = f'input[id^="toggle-"][id*="{st["match"]}"]'
        group = self.page.locator(f'details:has({sel})').first
        if await group.count() and not await group.evaluate("d => d.open"):
            await self.click_handle(group.locator("summary").first)
            await asyncio.sleep(0.6)
        btn = self.page.locator(f'.layer-item:has({sel}) > .layer-info-btn').first
        await btn.scroll_into_view_if_needed()
        b = await btn.bounding_box()
        await self.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
        await asyncio.sleep(0.2)
        await self.page.mouse.click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
        await asyncio.sleep(0.4)

    async def do_group(self, st):
        """Open or close a layer group in the View tab by its title."""
        await self.ensure_tab("layers")
        g = self.page.locator("details.layer-group", has=self.page.locator("summary", has_text=st["title"])).first
        if await g.evaluate("d => d.open") != st.get("open", True):
            await self.click_handle(g.locator("summary").first)
            await asyncio.sleep(0.5)

    async def do_scroll(self, st):
        """Scroll the View tab's list smoothly to an element or by pixels."""
        await self.ensure_tab("layers")
        await self.page.evaluate("""async ([sel, dy, s]) => {
            const e = sel && document.querySelector(sel);
            let box = document.querySelector('#sidebar-layers-pane');
            while (box && box.scrollHeight <= box.clientHeight + 2) box = box.parentElement;
            if (!box) return;
            const y0 = box.scrollTop;
            const y1 = e ? y0 + e.getBoundingClientRect().top - box.getBoundingClientRect().top - 40 : y0 + dy;
            const t0 = performance.now();
            await new Promise(done => { const f = () => { const u = Math.min(1, (performance.now() - t0) / (s * 1000));
                box.scrollTop = y0 + (y1 - y0) * u * u * (3 - 2 * u); u < 1 ? requestAnimationFrame(f) : done(); }; f(); });
        }""", [st.get("sel"), st.get("dy", 0), st.get("s", 1)])

    async def do_version(self, st):
        """Choose a version (such as a year) from a layer's dropdown."""
        await self.ensure_tab("layers")
        sel = f'.layer-item:has(input[id^="toggle-"][id*="{st["match"]}"]) select'
        box = self.page.locator(sel).first
        await box.scroll_into_view_if_needed()
        b = await box.bounding_box()
        await self.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
        await asyncio.sleep(0.2)
        await self.page.mouse.down()
        await self.page.mouse.up()
        await asyncio.sleep(0.3)
        await box.select_option(label=st["label"])
        await asyncio.sleep(0.4)

    async def do_mark(self, st):
        self.mark(st["name"])

    async def do_credits(self, st):
        """Fade in a full-screen card over the map: a heading and a table of
        ROWS, each [name, source], with an optional NOTE line below."""
        await self.page.evaluate("""([title, rows, note, ms]) => {
            const esc = t => t.replace(/[&<>]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;'}[c]));
            const d = document.createElement('div');
            d.id = 'recorder-credits';
            d.style.cssText = `position:fixed;inset:0;z-index:100000;display:flex;align-items:center;justify-content:center;
                background:rgba(10,22,14,0.94);color:#eef2ea;font-family:Inter,system-ui,sans-serif;opacity:0;transition:opacity ${ms}ms`;
            d.innerHTML = `<div style="max-width:1300px;padding:40px 56px">
                <div style="font-size:34px;font-weight:600;margin-bottom:28px">${esc(title)}</div>
                <table style="border-collapse:collapse;font-size:21px;line-height:1.35">${rows.map(([a, b]) =>
                    `<tr><td style="padding:7px 36px 7px 0;font-weight:600;vertical-align:top;white-space:nowrap">${esc(a)}</td>
                     <td style="padding:7px 0;color:#c9d4c3">${esc(b)}</td></tr>`).join('')}</table>
                ${note ? `<div style="margin-top:26px;font-size:17px;color:#9fb09a">${esc(note)}</div>` : ''}</div>`;
            document.body.appendChild(d);
            requestAnimationFrame(() => requestAnimationFrame(() => { d.style.opacity = 1; }));
        }""", [st.get("title", "Data sources"), st["rows"], st.get("note", ""), int(st.get("fade", 1.2) * 1000)])
        self.mark("credits")

    async def do_mosaic_pause(self, st):
        """Hold the mosaic to the frame shown: hidden frames and the frame
        kept under it are removed, and no frame loads ahead until
        mosaic_resume. A test of whether the extra raster layers are what
        leaves 3D terrain undrawn during a pull-back."""
        self.mosaic_paused = True
        while self.mosaic_paused != "done":
            await asyncio.sleep(0.2)
        if st.get("hillshade"):
            # Hill shading is one more layer on the terrain: hidden too.
            await self.page.evaluate("""() => { const m = window.__demoMap;
                if (m.getLayer('recorder-hillshade')) m.setLayoutProperty('recorder-hillshade', 'visibility', 'none'); }""")

    async def do_mosaic_resume(self, st):
        self.mosaic_paused = False
        # Hill shading hidden by mosaic_pause fades back in over a second.
        await self.page.evaluate("""() => { const m = window.__demoMap; const id = 'recorder-hillshade';
            if (!m.getLayer(id) || m.getLayoutProperty(id, 'visibility') !== 'none') return;
            const ex = m.getPaintProperty(id, 'hillshade-exaggeration') ?? 0.5;
            m.setPaintProperty(id, 'hillshade-exaggeration-transition', { duration: 0, delay: 0 });
            m.setPaintProperty(id, 'hillshade-exaggeration', 0);
            m.setLayoutProperty(id, 'visibility', 'visible');
            requestAnimationFrame(() => { m.setPaintProperty(id, 'hillshade-exaggeration-transition', { duration: 1000, delay: 0 });
                m.setPaintProperty(id, 'hillshade-exaggeration', ex); }); }""")
        self.mark("mosaic:resume")

    async def do_mosaic_preload(self, st):
        """Load the mosaic frames for the clock dates given ("MM-DD"), unseen,
        before a clock jump reaches them."""
        self.mosaic_preload.extend(st["dates"])
        while self.mosaic_preload:
            await asyncio.sleep(0.2)

    async def do_mosaic_stop(self, st):
        """End the mosaic preview: its frames and hill shading fade out over
        S seconds and are removed, and the follower stops adding frames."""
        self.mosaic_stopped = True
        fade = st.get("s", 1.5)
        await self.page.evaluate("""ms => { const m = window.__demoMap;
            const ids = m.getStyle().layers.map(l => l.id).filter(id => id.startsWith('recorder-mosaic-') || id === 'recorder-hillshade');
            for (const id of ids) {
                const t = { duration: ms, delay: 0 };
                if (id === 'recorder-hillshade') { m.setPaintProperty(id, 'hillshade-exaggeration-transition', t); m.setPaintProperty(id, 'hillshade-exaggeration', 0); }
                else { m.setPaintProperty(id, 'raster-opacity-transition', t); m.setPaintProperty(id, 'raster-opacity', 0); }
            }
            setTimeout(() => { for (const id of ids) { if (m.getLayer(id)) m.removeLayer(id);
                if (id !== 'recorder-hillshade' && m.getSource(id)) m.removeSource(id); } }, ms + 200); }""", int(fade * 1000))
        self.mark("mosaic:stop")

    async def follow_mosaic(self, cfg):
        """Draw a server-side STAC mosaic for the clock's month, as a preview of
        the imagery layer's mosaic mode (SchmidtDSE/glen#658).

        cfg is {"year", "url", "params", "minzoom", "hillshade"}: URL is the
        tile template up to {z}/{x}/{y}.png, and PARAMS are its query pairs
        apart from the date window. Each month gets its own raster source,
        drawn above the last, which is removed a few seconds later once the new
        one has drawn. Hill shading from the app's terrain goes above the
        mosaic. A test take only.

        With "step_days" the frame changes every STEP days of the clock
        instead of each month, and draws a window of "window_days" (default
        30) centred on that day. With "keep_previous" the frame before stays
        under the new one, so where the new window has no clear scene the map
        shows the last clear view instead of the basemap. The next "preload"
        frames (default 2) load unseen ahead of the clock."""
        from urllib.parse import urlencode
        year, last, n = cfg["year"], None, 0
        step, window = cfg.get("step_days"), cfg.get("window_days", 30)
        lag = 2 if cfg.get("keep_previous") else 1
        await self.page.wait_for_function("!!window.__demoMap && !!window.__demoMap.getSource('terrain-dem')", timeout=120000)
        before = await self.page.evaluate("""hs => { const m = window.__demoMap;
            const first = m.getStyle().layers.map(l => l.id).find(id => id.startsWith('layer-'));
            if (hs) m.addLayer({ id: 'recorder-hillshade', type: 'hillshade', source: 'terrain-dem', paint: hs }, first);
            return hs ? 'recorder-hillshade' : first; }""", cfg.get("hillshade"))
        self.mark("mosaic:start", before=before)
        ahead = cfg.get("preload", 2)

        def window_of(key):
            if step:
                mid = datetime.date(year, 1, 1) + datetime.timedelta(days=key * step + step // 2)
                a, b = mid - datetime.timedelta(days=window // 2), mid + datetime.timedelta(days=window - window // 2 - 1)
                return f"{a}T00:00:00Z/{b}T23:59:59Z", str(mid)
            if not 1 <= key <= 12:
                return None, None
            days = calendar.monthrange(year, key)[1]
            return f"{year}-{key:02d}-01T00:00:00Z/{year}-{key:02d}-{days:02d}T23:59:59Z", f"{year}-{key:02d}"

        # Frames for the next PRELOAD steps are added at zero opacity under
        # the one shown, so their tiles have loaded by the time the clock
        # reaches them and the switch is only a change of opacity.
        frames = {}

        async def add(key, opacity, under):
            dt, _ = window_of(key)
            if dt is None or key in frames:
                return
            fid = f"recorder-mosaic-{key}"
            tiles = f"{cfg['url']}/{{z}}/{{x}}/{{y}}.png?" + urlencode([("datetime", dt)] + [tuple(x) for x in cfg["params"]])
            await self.page.evaluate("""([id, tiles, minzoom, before, opacity]) => { const m = window.__demoMap;
                m.addSource(id, { type: 'raster', tiles: [tiles], tileSize: 256, minzoom });
                m.addLayer({ id, type: 'raster', source: id, minzoom,
                    paint: { 'raster-fade-duration': 0, 'raster-opacity': opacity,
                             'raster-opacity-transition': { duration: 300, delay: 0 } } }, before); }""",
                [fid, tiles, cfg.get("minzoom", 7), under, opacity])
            frames[key] = fid

        self.mosaic_stopped = False
        self.mosaic_preload = []
        self.mosaic_paused = False
        while not self.mosaic_stopped:
            if self.mosaic_paused is True and last is not None:
                for k in [k for k in frames if k != last]:
                    await self.page.evaluate("""id => { const m = window.__demoMap;
                        if (m.getLayer(id)) m.removeLayer(id); if (m.getSource(id)) m.removeSource(id); }""", frames.pop(k))
                self.mosaic_paused = "done"
                self.mark("mosaic:pause", frame=window_of(last)[1])
            while self.mosaic_preload and last is not None:
                d = time.strptime(f"{self.mosaic_preload.pop(0)} {year}", "%m-%d %Y")
                k = d.tm_mon if not step else (d.tm_yday - 1) // step
                await add(k, 0, frames[last])
                self.mark("mosaic:preload", frame=window_of(k)[1])
            shown = await self.page.evaluate("""() => [...document.querySelectorAll('.anim-controls .anim-time')]
                .map(e => e.textContent.trim()).find(Boolean) || ''""")
            try:
                t = time.strptime(f"{shown} {year}", "%d %b %Y")
            except ValueError:
                t = None
            key = None if not t else (t.tm_mon if not step else (t.tm_yday - 1) // step)
            if t and key != last:
                await add(key, 1, before)
                fid = frames[key]
                await self.page.evaluate("""([id, before]) => { const m = window.__demoMap;
                    m.moveLayer(id, before); m.setPaintProperty(id, 'raster-opacity', 1); }""", [fid, before])
                # Keep the frame just shown under the new one when asked;
                # drop older ones, and preloads the clock skipped, a few
                # seconds later.
                keep = {key} | ({last} if lag == 2 and last is not None and not self.mosaic_paused else set())
                old = [k for k in frames if k < key and k not in keep]
                for k in old:
                    await self.page.evaluate("""id => { const m = window.__demoMap; setTimeout(() => {
                        if (m.getLayer(id)) m.removeLayer(id); if (m.getSource(id)) m.removeSource(id); }, 6000); }""", frames.pop(k))
                for k in range(key + 1, key + 1 + (0 if self.mosaic_paused else ahead)):
                    await add(k, 0, fid)
                dt, label = window_of(key)
                self.mark("mosaic", clock=shown, frame=label, window=dt, preloaded=sorted(k for k in frames if k > key))
                last = key
            await asyncio.sleep(0.5)

    async def follow_imagery(self, cfg):
        """Keep the imagery layer's month in step with the seasonal clock.

        cfg is {"year": 2019}. Each time the clock enters a new month the layer
        is set to that month of the year given, with its own setTime. The
        recorder moves the camera with jumpTo on every frame, so the layer's
        search on moveend waits until a flight ends; the view is searched again
        every REFRESH seconds as it would be after a pause. Each month's mark
        logs the scenes drawn and the imagery layers on the map, which shows
        whether the last month's scenes were dropped."""
        year, every = cfg["year"], cfg.get("refresh", 2)
        last = None
        if cfg.get("render"):
            # A preview of a band expression in place of the true-colour asset,
            # which GLEN's imagery layer cannot draw yet: each scene's tiles come
            # from TiTiler's STAC endpoint for its item. A test take only.
            await self.page.wait_for_function("!!window.__imagery", timeout=120000)
            await self.page.evaluate("""r => { const i = window.__imagery;
                const base = i.tileUrl('https://example.com/x.tif').split('/cog/')[0];
                const q = new URLSearchParams({asset_as_band: 'true'});
                for (const [k, v] of Object.entries(r)) if (k !== 'assets') q.set(k, typeof v === 'string' ? v : JSON.stringify(v));
                for (const a of r.assets) q.append('assets', a);
                i.tileUrl = (href) => {
                    const id = href.split('/').slice(-2, -1)[0];
                    const item = `${i.api}/collections/${i.collection}/items/${id}`;
                    return `${base}/stac/tiles/WebMercatorQuad/{z}/{x}/{y}.png?url=${encodeURIComponent(item)}&${q}`;
                };
                return base; }""", cfg["render"])
            self.mark("imagery:render", assets=cfg["render"]["assets"], expression=cfg["render"].get("expression"))
        if cfg.get("hillshade") is not None:
            # Shading from the app's terrain, drawn just above the imagery, so a
            # flat-coloured overlay still shows the relief. A test take only.
            await self.page.wait_for_function("!!window.__imagery && !!window.__demoMap.getSource('terrain-dem')", timeout=120000)
            placed = await self.page.evaluate("""paint => { const m = window.__demoMap, i = window.__imagery;
                const ids = m.getStyle().layers.map(l => l.id), k = ids.indexOf(i.anchorId);
                const before = k >= 0 && k + 1 < ids.length ? ids[k + 1] : undefined;
                m.addLayer({ id: 'recorder-hillshade', type: 'hillshade', source: 'terrain-dem', paint }, before);
                return before || 'top'; }""", cfg["hillshade"])
            self.mark("imagery:hillshade", before=placed)
        while True:
            shown = await self.page.evaluate("""() => [...document.querySelectorAll('.anim-controls .anim-time')]
                .map(e => e.textContent.trim()).find(Boolean) || ''""")
            try:
                month = time.strptime(f"{shown} 2001", "%d %b %Y").tm_mon
            except ValueError:
                month = None
            state = await self.page.evaluate("""([d, go]) => { const i = window.__imagery; if (!i) return null;
                if (d) i.setTime({date: d}); else if (go) i.refresh();
                const m = window.__demoMap;
                return {scenes: i.scenes.length, window: i.window,
                        layers: m.getStyle().layers.filter(l => l.id.startsWith('layer-imagery-')).length}; }""",
                [f"{year}-{month:02d}" if month and month != last else None, True])
            if month and month != last:
                self.mark("imagery", clock=shown, month=f"{year}-{month:02d}", **(state or {"hooked": False}))
                last = month
            await asyncio.sleep(every)


def warm(urls, hits=3, workers=12):
    """Request each URL until the cache in front of TiTiler answers HIT, at most
    HITS + 1 times; then once more each, again for any that missed (an early
    tile may have left the cache while later ones were warmed)."""
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor
    t0 = time.time()

    def one(u, tries):
        for _ in range(tries):
            try:
                with urllib.request.urlopen(u, timeout=120) as r:
                    r.read()
                    if r.headers.get("x-cache-status", "").upper() == "HIT":
                        return "hit"
            except Exception:
                return "error"
        return "miss"

    with ThreadPoolExecutor(workers) as ex:
        first = list(ex.map(lambda u: one(u, hits + 1), urls))
        again = list(ex.map(lambda u: one(u, hits + 1), urls))
    return {"hit": again.count("hit"), "miss": again.count("miss"), "error": again.count("error"),
            "first_pass_hit": first.count("hit"), "minutes": round((time.time() - t0) / 60, 1)}


async def main(script, out):
    cfg = json.loads(Path(script).read_text())
    out.mkdir(parents=True, exist_ok=True)
    w, h = cfg.get("size", [1920, 1080])
    async with async_playwright() as p:
        kw = {"args": CHROME.get("args", CHROME_ARGS)}
        if CHROME.get("channel"):
            kw["channel"] = CHROME["channel"]
        browser = await p.chromium.launch(**kw)
        page = await browser.new_page(viewport={"width": w, "height": h})
        await page.add_init_script(INIT_JS)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)[:300]))
        s = Session(page, out)
        if cfg.get("layers_input"):
            # The take uses this branch's layer list in place of the deployed one.
            body = (Path(script).parent / cfg["layers_input"]).read_text()
            if cfg.get("layers_input_patch"):
                # Settings for this take only, by asset id: the opening's herd filter.
                li = json.loads(body)
                for c in li["collections"]:
                    for a in (c.get("assets", []) if isinstance(c, dict) else []):
                        if isinstance(a, dict) and a.get("id") in cfg["layers_input_patch"]:
                            a.update(cfg["layers_input_patch"][a["id"]])
                body = json.dumps(li)
            if cfg.get("imagery_settings"):
                # Settings for this take only, for every STAC imagery layer.
                li = json.loads(body)
                for c in li["collections"]:
                    if isinstance(c, dict) and "imagery" in c:
                        c["imagery"].update(cfg["imagery_settings"])
                body = json.dumps(li)
            if cfg.get("glen"):
                body = re.sub(r"glen@[\w.]+", f"glen@{cfg['glen']}", body)
            await page.route("**/layers-input.json", lambda r: r.fulfill(body=body, content_type="application/json"))
        if cfg.get("glen"):
            # The take loads GLEN at this commit: the branch's page, with every
            # GLEN URL moved to it.
            page_html = re.sub(r"glen@[\w.]+", f"glen@{cfg['glen']}",
                               (Path(script).parent / cfg.get("index_html", "../../index.html")).read_text())
            await page.route(cfg["url"], lambda r: r.fulfill(body=page_html, content_type="text/html"))
        async def boot():
            await page.goto(cfg["url"], wait_until="load")
            # Animated layers keep loading data, so map.loaded() may never settle.
            await page.wait_for_function("!!window.__demoMap", timeout=300000)
            await page.wait_for_function("!document.querySelector('.glen-boot, .glen-boot-bar')", timeout=300000)
            await page.wait_for_function(SEND_IDLE, timeout=300000)
            print("WebGL renderer:", await page.evaluate("""(() => { const g = document.createElement('canvas').getContext('webgl');
                const d = g.getExtension('WEBGL_debug_renderer_info'); return d ? g.getParameter(d.UNMASKED_RENDERER_WEBGL) : '?'; })()"""))
            await asyncio.sleep(3)
            # Steps before recording: put the app in its opening state.
            for st in cfg.get("setup", []):
                await getattr(s, f"do_{st['do']}")(st)
            await asyncio.sleep(cfg.get("settle", 3))

        await boot()
        if cfg.get("warm"):
            # A rehearsal of the steps, unrecorded, that notes every tile the
            # page asks TiTiler for; then each is requested until the cache in
            # front of TiTiler holds it, and the page starts again to record.
            host = cfg["warm"].get("host", "titiler.nrp-nautilus.io")
            tiles = []
            note = lambda r: tiles.append(r.url) if host in r.url and "/tiles/" in r.url else None
            page.on("request", note)
            s.mark("rehearse")
            follow = (asyncio.create_task(s.follow_imagery(cfg["imagery_follow"])) if cfg.get("imagery_follow")
                      else asyncio.create_task(s.follow_mosaic(cfg["mosaic_follow"])) if cfg.get("mosaic_follow") else None)
            # With "until", the rehearsal stops at that mark: the steps after
            # it ask no tiles of HOST, and some of them ask the chat agent.
            until = cfg["warm"].get("until")
            for st in cfg["steps"]:
                if until and st["do"] == "mark" and st["name"] == until:
                    break
                await getattr(s, f"do_{st['do']}")(st)
            if follow:
                follow.cancel()
            urls = list(dict.fromkeys(tiles))
            s.mark("warm", tiles=len(urls))
            stats = await asyncio.to_thread(warm, urls, cfg["warm"].get("hits", 3), cfg["warm"].get("workers", 12))
            s.mark("warmed", **stats)
            page.remove_listener("request", note)
            s.events = []  # the take keeps only the recording's marks; the log has these
            await boot()
        await s.start_screencast()
        s.mark("start")
        follow = (asyncio.create_task(s.follow_imagery(cfg["imagery_follow"])) if cfg.get("imagery_follow")
                      else asyncio.create_task(s.follow_mosaic(cfg["mosaic_follow"])) if cfg.get("mosaic_follow") else None)
        try:
            for st in cfg["steps"]:
                await getattr(s, f"do_{st['do']}")(st)
        finally:
            # Keep what was recorded, even if a step failed.
            if follow:
                follow.cancel()
            s.mark("stop")
            await s.stop_screencast()
            await browser.close()
            (out / "frames.json").write_text(json.dumps(s.frames))
            (out / "events.json").write_text(json.dumps(s.events, indent=1))
    dur = s.frames[-1]["t"] - s.frames[0]["t"] if s.frames else 0
    print(f"{len(s.frames)} frames over {dur:.0f} s, {len(s.frames) / max(dur, 1):.1f} fps; page errors {errors[:3]}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], Path(sys.argv[2])))
