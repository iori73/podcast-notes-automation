"""Read Spotify "Your Episodes" from the web player.

Why a browser and not the Web API: the Web API answers every request from this
app with 403 "Active premium subscription required for the owner of the app"
(Spotify's development-mode rule), so /me/episodes is out of reach for free.
The web player shows the same list to the logged-in user. We keep a dedicated
Playwright profile: `english_audio.py login` opens it visibly once, and later
runs reuse the session headlessly.
"""

from __future__ import annotations

import time
from typing import List

YOUR_EPISODES_URL = "https://open.spotify.com/collection/your-episodes"

# Runs inside the page: scroll the virtualised list and collect one record per
# episode, newest first (the page is sorted by "Recently added" by default).
_COLLECT_JS = r"""
async (limit) => {
  const seen = new Map();
  const grab = () => {
    for (const a of document.querySelectorAll('main a[href*="/episode/"]')) {
      const m = a.getAttribute('href').match(/\/episode\/([A-Za-z0-9]+)/);
      if (!m || seen.has(m[1])) continue;
      // Climb to the row: the nearest ancestor that also holds a show link.
      let row = a;
      for (let i = 0; i < 8 && row.parentElement; i++) {
        row = row.parentElement;
        if (row.querySelector('a[href*="/show/"]')) break;
      }
      const show = row.querySelector('a[href*="/show/"]');
      const title = (a.textContent || '').trim();
      if (!title) continue;
      let snippet = '';
      for (const el of row.querySelectorAll('p, span, div')) {
        const t = (el.childElementCount === 0 ? el.textContent : '').trim();
        if (t.length > snippet.length && t !== title) snippet = t;
      }
      seen.set(m[1], {
        id: m[1],
        url: 'https://open.spotify.com/episode/' + m[1],
        title,
        show_name: show ? show.textContent.trim() : '',
        snippet: snippet.slice(0, 300),
        position: seen.size,
      });
    }
  };
  const scroller = [...document.querySelectorAll('main *, [data-overlayscrollbars-viewport]')]
    .find(el => el.scrollHeight > el.clientHeight + 200 &&
                getComputedStyle(el).overflowY.match(/auto|scroll/)) || document.scrollingElement;
  let stale = 0;
  while (seen.size < limit && stale < 4) {
    const before = seen.size;
    grab();
    scroller.scrollBy(0, scroller.clientHeight * 0.8);
    await new Promise(r => setTimeout(r, 900));
    stale = seen.size === before ? stale + 1 : 0;
  }
  grab();
  return [...seen.values()].slice(0, limit);
}
"""


class NeedsLogin(RuntimeError):
    pass


def _context(p, profile_dir: str, headless: bool):
    return p.chromium.launch_persistent_context(
        profile_dir,
        headless=headless,
        locale="ja-JP",
        viewport={"width": 1280, "height": 1400},
        args=["--disable-blink-features=AutomationControlled"],
    )


def login(profile_dir: str, timeout_s: int = 600) -> bool:
    """Open a visible browser on the Spotify login page; wait until logged in."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        ctx = _context(p, profile_dir, headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://accounts.spotify.com/login?continue=" + YOUR_EPISODES_URL)
        print("ブラウザで Spotify にログインしてください（最大10分待ちます）…")
        print("（Google / Apple でのログインは自動ブラウザでは拒否されることがあります。"
              "その場合はメールアドレスで「コードでログイン」かパスワードを使ってください）")
        deadline = time.time() + timeout_s
        ok = False
        while time.time() < deadline:
            try:
                # sp_dc is Spotify's long-lived web session cookie: present ⇔ logged in.
                if any(c["name"] == "sp_dc" for c in ctx.cookies("https://open.spotify.com")):
                    ok = True
                    time.sleep(3)  # let the redirect settle so the profile is flushed
                    break
                if not ctx.pages:  # the user closed the window
                    break
            except Exception:
                break
            time.sleep(2)
        ctx.close()
        return ok


def fetch_saved_episodes(profile_dir: str, limit: int = 60, headless: bool = True) -> List[dict]:
    """Return saved episodes, newest first. Raises NeedsLogin if the session expired."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        ctx = _context(p, profile_dir, headless=headless)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(YOUR_EPISODES_URL, wait_until="domcontentloaded", timeout=60000)
            try:
                page.wait_for_selector('main a[href*="/episode/"], [data-testid="login-button"]',
                                       timeout=30000)
            except Exception:
                pass
            time.sleep(2)
            if page.locator('[data-testid="login-button"]').count() > 0:
                raise NeedsLogin("Spotify web session is not logged in")
            items = page.evaluate(_COLLECT_JS, limit)
        finally:
            ctx.close()
    return items
