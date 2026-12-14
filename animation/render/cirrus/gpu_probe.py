#!/usr/bin/env python3
"""Find a Chromium setting that draws WebGL on the GPU in this container.

Prints the WebGL renderer for each candidate set of flags, and the first one
whose renderer is not SwiftShader, as `BEST <channel> <flags>`.
"""
import asyncio
import json
from playwright.async_api import async_playwright

CANDIDATES = [
    ("chromium", ["--use-angle=vulkan", "--enable-features=Vulkan", "--ignore-gpu-blocklist", "--enable-gpu"]),
    ("chromium", ["--use-gl=angle", "--use-angle=gl-egl", "--ignore-gpu-blocklist", "--enable-gpu"]),
    ("chromium", ["--use-gl=egl", "--ignore-gpu-blocklist", "--enable-gpu"]),
    (None, ["--use-angle=vulkan", "--enable-features=Vulkan", "--ignore-gpu-blocklist"]),
    (None, ["--use-gl=angle", "--use-angle=gl-egl", "--ignore-gpu-blocklist"]),
    (None, ["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"]),
]
JS = """() => { const c = document.createElement('canvas'); const g = c.getContext('webgl2') || c.getContext('webgl');
  if (!g) return 'no WebGL'; const e = g.getExtension('WEBGL_debug_renderer_info');
  return e ? g.getParameter(e.UNMASKED_RENDERER_WEBGL) : g.getParameter(g.RENDERER); }"""


async def main():
    best = None
    async with async_playwright() as p:
        for channel, flags in CANDIDATES:
            try:
                kw = {"args": flags}
                if channel:
                    kw["channel"] = channel
                b = await p.chromium.launch(**kw)
                pg = await b.new_page()
                r = await pg.evaluate(JS)
                await b.close()
            except Exception as e:
                r = f"error: {str(e).splitlines()[0]}"
            print(f"{channel or 'headless-shell'} {' '.join(flags)} -> {r}", flush=True)
            if best is None and "SwiftShader" not in r and not r.startswith(("error", "no WebGL")):
                best = (channel or "", flags)
    if best:
        print("BEST", json.dumps({"channel": best[0], "args": best[1]}))

asyncio.run(main())
