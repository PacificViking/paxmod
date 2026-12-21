#!/usr/bin/env python3
"""Paxmod acceptance driver. Runs INSIDE the test VM against a `-marionette` Firefox.

Phase 1 (fresh profile): install the xpi, dump diagnostics, apply the desired
settings via the options page, verify, then exit 75 to request a browser restart.

Phase 2 (same profile, fresh firefox): verify settings persisted, open favicon
test tabs, run the acceptance assertions (+ optional xdotool drag-and-drop
tests), take screenshots, write out/result.json.

Exit codes: 0 = all hard assertions pass, 1 = hard failure, 75 = restart
requested (phase 1 success), 2 = infrastructure error.
"""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from marionette_driver.marionette import Marionette
from marionette_driver.addons import Addons

ADDON_ID = 'paxmod@numirias'
GOLDEN_ANGLE = 137.508  # keep in sync with favicon_server.py

CHROME_DIAG = r"""
const out = {errors: []};
function grab(name, fn) { try { out[name] = fn(); } catch (e) { out.errors.push(name + ': ' + e); } }
let win = Services.wm.getMostRecentWindow('navigator:browser');
grab('appVersion', () => Services.appinfo.version);
grab('buildID', () => Services.appinfo.appBuildID);
grab('proto', () => {
  let ce = win.customElements.get('tabbrowser-tabs');
  if (!ce) return null;
  let names = [];
  for (let o = ce.prototype; o && o !== Object.prototype; o = Object.getPrototypeOf(o)) {
    names.push(...Object.getOwnPropertyNames(o));
  }
  let uniq = [...new Set(names)];
  return {
    dragish: uniq.filter(n => /drag|drop|wheel|select|pinn/i.test(n)).sort(),
    patched: {
      on_drop: typeof ce.prototype.on_drop,
      on_drop_orig: typeof ce.prototype.on_drop_orig,
      on_dragover: typeof ce.prototype.on_dragover,
      on_dragover_orig: typeof ce.prototype.on_dragover_orig,
      _handleTabSelect: typeof ce.prototype._handleTabSelect,
      _handleTabSelect_orig: typeof ce.prototype._handleTabSelect_orig,
      _positionPinnedTabs: typeof ce.prototype._positionPinnedTabs,
    },
  };
});
grab('moveTabTo', () => win.gBrowser.moveTabTo ? String(win.gBrowser.moveTabTo).slice(0, 500) : null);
grab('adoptTab', () => win.gBrowser.adoptTab ? String(win.gBrowser.adoptTab).slice(0, 300) : null);
grab('arrowscrollbox', () => {
  let asb = win.document.querySelector('#tabbrowser-arrowscrollbox');
  if (!asb) return null;
  let res = {onWheelType: typeof asb.on_wheel};
  if (asb.shadowRoot) {
    res.parts = [...asb.shadowRoot.querySelectorAll('[part]')]
      .map(e => e.tagName.toLowerCase() + ':' + e.getAttribute('part'));
    let slot = asb.shadowRoot.querySelector('scrollbox > slot');
    res.slotPart = slot ? slot.getAttribute('part') : 'NO-SLOT';
    res.shadowHTML = asb.shadowRoot.innerHTML.slice(0, 4000);
  }
  return res;
});
grab('cssVars', () => {
  let cs = win.getComputedStyle(win.document.querySelector('#navigator-toolbox'));
  let vars = {};
  for (let v of ['--paxmod-font', '--paxmod-tab-size', '--paxmod-min-tab-size',
                 '--paxmod-max-tab-size', '--tab-min-height', '--paxmod-max-tab-rows',
                 '--paxmod-display-newtab', '--paxmod-titlebar-display',
                 '--paxmod-display-close-button', '--tab-block-margin',
                 '--proton-tab-block-margin']) {
    vars[v] = cs.getPropertyValue(v).trim();
  }
  return vars;
});
grab('prefs', () => {
  let prefs = {};
  for (let p of ['browser.tabs.groups.enabled', 'extensions.experiments.enabled',
                 'xpinstall.signatures.required', 'sidebar.verticalTabs',
                 'extensions.manifestV2.enabled']) {
    let t = Services.prefs.getPrefType(p);
    prefs[p] = t === 0 ? 'ABSENT'
      : t === 128 ? Services.prefs.getBoolPref(p)
      : t === 32 ? Services.prefs.getStringPref(p)
      : Services.prefs.getIntPref(p);
    try { prefs[p + '.locked'] = Services.prefs.prefIsLocked(p); } catch (e) {}
  }
  return prefs;
});
grab('tabGroupElements', () => win.document.querySelectorAll('tab-group').length);
grab('pinnedContainers', () => ({
  pinned: !!win.document.querySelector('#pinned-tabs-container'),
  verticalPinned: !!win.document.querySelector('#vertical-pinned-tabs-container'),
}));
grab('tabsElAttrs', () => [...win.document.getElementById('tabbrowser-tabs').attributes]
  .map(a => a.name + '=' + String(a.value).slice(0, 60)));
grab('sheetRegistered', () => {
  let p = WebExtensionPolicy.getByID(arguments[0]);
  if (!p) return 'NO-POLICY';
  let sss = Cc['@mozilla.org/content/style-sheet-service;1'].getService(Ci.nsIStyleSheetService);
  return sss.sheetRegistered(Services.io.newURI(p.getURL('browser.css')), sss.AUTHOR_SHEET);
});
grab('tabCount', () => win.gBrowser.tabs.length);
return out;
"""

TAB_GEOMETRY = r"""
let wins = [...Services.wm.getEnumerator('navigator:browser')];
return wins.map(win => ({
  innerScreenX: win.mozInnerScreenX,
  innerScreenY: win.mozInnerScreenY,
  outerW: win.outerWidth,
  outerH: win.outerHeight,
  tabs: [...win.gBrowser.tabs].map(t => {
    let r = t.getBoundingClientRect();
    let lc = t.querySelector('.tab-label-container');
    let lr = lc ? lc.getBoundingClientRect() : null;
    let lab = t.querySelector('.tab-label');
    return {
      url: (t.linkedBrowser && t.linkedBrowser.currentURI) ? t.linkedBrowser.currentURI.spec : '',
      pinned: !!t.pinned,
      selected: !!t.selected,
      x: r.x, y: r.y, w: r.width, h: r.height,
      sx: win.mozInnerScreenX + r.x + r.width / 2,
      sy: win.mozInnerScreenY + r.y + r.height / 2,
      labelW: lr ? lr.width : null,
      color: lab ? win.getComputedStyle(lab).color : null,
      image: (t.getAttribute('image') || '').slice(0, 160),
    };
  }),
}));
"""


GROUP_PROBE = r"""
let win = Services.wm.getMostRecentWindow('navigator:browser');
let asb = win.document.querySelector('#tabbrowser-arrowscrollbox');
let slot = asb && asb.shadowRoot ? asb.shadowRoot.querySelector('scrollbox > slot') : null;
// The slot is display:contents when the containers are dissolved, so it has no
// box; then #tabbrowser-tabs is the real wrapping/scrolling container.
let strip = win.document.getElementById('tabbrowser-tabs');
let scroller = (slot && slot.clientWidth > 0) ? slot : strip;
let sr = scroller ? scroller.getBoundingClientRect() : null;
let r1 = n => Math.round(n * 10) / 10;
let rect = el => {
  let r = el.getBoundingClientRect();
  return {x: r1(r.x), y: r1(r.y), w: r1(r.width), h: r1(r.height),
          right: r1(r.right), bottom: r1(r.bottom)};
};
let groups = [...win.document.querySelectorAll('tab-group')].map(g => ({
  id: g.id || null,
  label: g.getAttribute('label'),
  collapsed: g.hasAttribute('collapsed'),
  rect: rect(g),
  display: win.getComputedStyle(g).display,
  flexWrap: win.getComputedStyle(g).flexWrap,
  tabCount: g.querySelectorAll('tab').length,
  tabRects: [...g.querySelectorAll('tab')].map(rect),
  labelRect: (() => {
    let l = g.querySelector('.tab-group-label-container') || g.querySelector('.tab-group-label');
    return l ? rect(l) : null;
  })(),
  labelStyle: (() => {
    let c = g.querySelector('.tab-group-label-container');
    let l = g.querySelector('.tab-group-label');
    if (!c || !l) { return null; }
    let cs = win.getComputedStyle(c), ls = win.getComputedStyle(l);
    return {
      containerMargin: [cs.marginTop, cs.marginRight, cs.marginBottom, cs.marginLeft].join(' '),
      labelRect: rect(l),
      labelOutline: ls.outlineStyle,
      labelBoxShadow: ls.boxShadow,
      labelRadius: ls.borderTopLeftRadius,
      labelBorder: ls.borderTopWidth,
    };
  })(),
}));
return {
  slot: sr ? {measured: scroller === strip ? 'tabbrowser-tabs' : 'slot',
              x: r1(sr.x), y: r1(sr.y), w: r1(sr.width), h: r1(sr.height), right: r1(sr.right),
              scrollW: scroller.scrollWidth, clientW: scroller.clientWidth,
              scrollH: scroller.scrollHeight, clientH: scroller.clientHeight} : null,
  groups: groups,
  dndElements: (() => {
    try {
      let te = win.document.getElementById('tabbrowser-tabs');
      return [...te.dragAndDropElements].map(e =>
        e.tagName.toLowerCase() + '@y' + Math.round(e.getBoundingClientRect().y) +
        ',h' + Math.round(e.getBoundingClientRect().height) +
        ',i' + e.elementIndex);
    } catch (e) { return 'ERR: ' + e; }
  })(),
};
"""

CREATE_GROUP = r"""
let win = Services.wm.getMostRecentWindow('navigator:browser');
let n = arguments[0];
let spec = t => (t.linkedBrowser && t.linkedBrowser.currentURI) ? t.linkedBrowser.currentURI.spec : '';
let site = [...win.gBrowser.tabs].filter(t => !t.pinned && /\/site\//.test(spec(t)));
if (site.length < n + 2) { return {error: 'not enough site tabs: ' + site.length}; }
let picked = site.slice(1, 1 + n);
let g = null, err = null;
try {
  g = win.gBrowser.addTabGroup(picked, {label: 'paxgrp', color: 'blue'});
} catch (e1) {
  err = 'form1: ' + e1;
  try { g = win.gBrowser.addTabGroup(picked); } catch (e2) { err += ' | form2: ' + e2; }
}
return {
  created: !!g,
  err: err,
  api: typeof win.gBrowser.addTabGroup,
  groupCount: win.document.querySelectorAll('tab-group').length,
  urls: picked.map(spec),
};
"""


# --- overflow (--overflow): more tab rows than maxTabRows shows ---------------

# The scrolling tab list: its client rect, scroll state, row tops, and which
# tabs are fully inside the visible part. Tabs with no box (hidden, or in a
# collapsed group) are left out.
STRIP = r"""
let win = Services.wm.getMostRecentWindow('navigator:browser');
let t = win.document.getElementById('tabbrowser-tabs');
let r = t.getBoundingClientRect();
let boxed = [...win.gBrowser.tabs].map((x, i) => [i, x, x.getBoundingClientRect()])
  .filter(([i, x, q]) => !x.hidden && q.width > 0 && q.height > 0);
let tops = [...new Set(boxed.filter(([i, x]) => !x.pinned).map(([i, x, q]) => Math.round(q.top)))]
  .sort((a, b) => a - b);
let vis = boxed.filter(([i, x, q]) => q.top >= r.top - 1 && q.bottom <= r.bottom + 1)
  .map(([i, x, q]) => [i, Math.round(q.top)]);
return {scrollTop: t.scrollTop, scrollHeight: t.scrollHeight, clientHeight: t.clientHeight,
        top: r.top, bottom: r.bottom, left: r.left, right: r.right,
        isx: win.mozInnerScreenX, isy: win.mozInnerScreenY,
        selected: win.gBrowser.selectedTab._tPos, n: win.gBrowser.tabs.length,
        rowTops: tops, pitch: tops.length > 1 ? tops[1] - tops[0] : 0, visible: vis,
        clientWidth: t.clientWidth, scrollbarWidth: getComputedStyle(t).scrollbarWidth,
        dragging: t.hasAttribute('paxmod-dragging')};
"""

TAB_RECT = r"""
let win = Services.wm.getMostRecentWindow('navigator:browser');
let r = win.gBrowser.tabs[arguments[0]].getBoundingClientRect();
return {x: r.x, y: r.y, w: r.width, h: r.height,
        sx: win.mozInnerScreenX + r.x + r.width / 2,
        sy: win.mozInnerScreenY + r.y + r.height / 2};
"""

# Select tab arguments[0]; with arguments[1], multi-select the next tab too.
SELECT_TABS = r"""
let g = Services.wm.getMostRecentWindow('navigator:browser').gBrowser;
g.clearMultiSelectedTabs();
g.selectedTab = g.tabs[arguments[0]];
if (arguments[1]) g.addToMultiSelectedTabs(g.tabs[arguments[0] + 1]);
return g.multiSelectedTabsCount;
"""

# Everything paxmod's experiment hooks into, as seen from the chrome window.
# Note Firefox's own arrowscrollbox already declares part="items-wrapper", so
# an unpatched slot keeps that value; it is not a leftover.
PATCH_STATE = r"""
let win = Services.wm.getMostRecentWindow('navigator:browser');
let tabsEl = win.document.getElementById('tabbrowser-tabs');
let proto = Object.getPrototypeOf(tabsEl.tabDragAndDrop);
let tabsProto = win.customElements.get('tabbrowser-tabs').prototype;
let slot = win.document.querySelector('#tabbrowser-arrowscrollbox')
  .shadowRoot.querySelector('scrollbox > slot');
let tabs = [...win.gBrowser.tabs].filter(x => !x.pinned && !x.hidden);
let tops = new Set(tabs.map(x => Math.round(x.getBoundingClientRect().top)));
let r = tabs[tabs.length - 1].getBoundingClientRect();
return {dndPatched: Object.prototype.hasOwnProperty.call(proto, '_getDropIndex_orig'),
        dropIndexIsPaxmod: String(proto._getDropIndex).includes('rowAwareDropIndex'),
        selectPatched: !!tabsProto._handleTabSelect_orig,
        dragScroll: !!tabsEl._paxmodDragScroll,
        part: slot ? slot.getAttribute('part') : 'NO-SLOT',
        rows: tops.size, lastTab: [Math.round(r.width), Math.round(r.height)]};
"""

ADDON_TOGGLE = r"""
let cb = arguments[arguments.length - 1];
let {AddonManager} = ChromeUtils.importESModule('resource://gre/modules/AddonManager.sys.mjs');
AddonManager.getAddonByID(arguments[1])
  .then(a => (arguments[0] ? a.enable() : a.disable()).then(() => a))
  .then(a => cb({ok: true, active: a.isActive}), e => cb({ok: false, err: String(e)}));
"""


def log(*args):
    print('[driver]', *args, flush=True)


class Driver:
    def __init__(self, args):
        self.args = args
        self.out = Path(args.out)
        self.assertions = []
        self.client = None

    # ---------- infrastructure ----------

    def connect(self, timeout=90):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                c = Marionette(host='127.0.0.1', port=self.args.port, socket_timeout=120)
                c.start_session()
                self.client = c
                log('marionette session started')
                return
            except Exception as e:  # noqa: BLE001 - retry anything until deadline
                last = e
                time.sleep(2)
        raise RuntimeError(f'cannot connect to marionette: {last}')

    def chrome(self, script, args=None):
        with self.client.using_context('chrome'):
            return self.client.execute_script(script, script_args=args or [],
                                              new_sandbox=False)

    def chrome_async(self, script, args=None):
        with self.client.using_context('chrome'):
            return self.client.execute_async_script(script, script_args=args or [],
                                                    new_sandbox=False)

    def shot(self, name):
        """X11 root grab (captures all windows + decorations)."""
        try:
            subprocess.run(['import', '-window', 'root', str(self.out / name)],
                           check=True, timeout=30)
            log('screenshot:', name)
        except Exception as e:  # noqa: BLE001
            log('screenshot failed:', name, e)

    def window_shot(self, name):
        """Marionette chrome-window screenshot of the current window."""
        try:
            with self.client.using_context('chrome'):
                data = self.client.screenshot(format='binary', full=False)
            (self.out / name).write_bytes(data)
            log('window screenshot:', name)
        except Exception as e:  # noqa: BLE001
            log('window screenshot failed:', name, e)

    def check(self, aid, desc, passed, hard=True, detail=''):
        self.assertions.append({'id': aid, 'desc': desc, 'pass': bool(passed),
                                'hard': hard, 'detail': str(detail)[:2000]})
        log(f"{'PASS' if passed else 'FAIL'}{'' if hard else ' (soft)'} {aid}: {desc}"
            + ('' if passed else f' -- {detail}'))

    def write_result(self, phase, diag=None):
        hard_ok = all(a['pass'] for a in self.assertions if a['hard'])
        result = {
            'phase': phase,
            'ff_version': (diag or {}).get('appVersion'),
            'buildID': (diag or {}).get('buildID'),
            'assertions': self.assertions,
            'pass': hard_ok,
        }
        (self.out / 'result.json').write_text(json.dumps(result, indent=2))
        return hard_ok

    # ---------- shared helpers ----------

    def diagnostics(self, fname):
        diag = self.chrome(CHROME_DIAG, [ADDON_ID])
        (self.out / fname).write_text(json.dumps(diag, indent=2, default=str))
        log('diagnostics written:', fname,
            '| ff', diag.get('appVersion'), diag.get('buildID'))
        return diag

    def addon_info(self):
        return self.chrome_async(r"""
            let cb = arguments[arguments.length - 1];
            (async () => {
              const {AddonManager} =
                ChromeUtils.importESModule('resource://gre/modules/AddonManager.sys.mjs');
              let a = await AddonManager.getAddonByID(arguments[0]);
              cb(a ? {version: a.version, isActive: a.isActive,
                      appDisabled: a.appDisabled, signedState: a.signedState} : null);
            })().catch(e => cb({error: String(e)}));
        """, [ADDON_ID])

    def extension_uuid(self):
        raw = self.chrome(
            "return Services.prefs.getStringPref('extensions.webextensions.uuids');")
        return json.loads(raw)[ADDON_ID]

    def missing_api_tab(self):
        urls = self.chrome("""
            let win = Services.wm.getMostRecentWindow('navigator:browser');
            return [...win.gBrowser.tabs].map(t =>
              (t.linkedBrowser && t.linkedBrowser.currentURI) ? t.linkedBrowser.currentURI.spec : '');
        """)
        return [u for u in urls if 'missing_api' in u]

    def read_options_form(self, keys):
        uuid = self.extension_uuid()
        url = f'moz-extension://{uuid}/options/options.html'
        with self.client.using_context('content'):
            self.client.navigate(url)
            # wait until options.js populated the form (number fields non-empty)
            deadline = time.time() + 15
            while time.time() < deadline:
                ready = self.client.execute_script("""
                    let el = document.getElementById('tabSize');
                    return !!(el && el.value !== '');
                """)
                if ready:
                    break
                time.sleep(0.5)
            return self.client.execute_script("""
                let out = {};
                for (let k of arguments[0]) {
                  let el = document.getElementById(k);
                  out[k] = el ? (el.type === 'checkbox' ? el.checked : el.value) : null;
                }
                return out;
            """, script_args=[keys])

    def settings_match(self, form, settings):
        mismatches = []
        for k, v in settings.items():
            got = form.get(k)
            if isinstance(v, bool):
                ok = bool(got) == v
            else:
                ok = str(got) == str(v)
            if not ok:
                mismatches.append(f'{k}: want {v!r} got {got!r}')
        return mismatches

    # ---------- phase 1 ----------

    def phase1(self):
        settings = json.loads(Path(self.args.settings).read_text())
        self.connect()
        diag = self.diagnostics('diagnostics-preinstall.json')

        addons = Addons(self.client)
        try:
            addons.install(str(Path(self.args.xpi).resolve()))
            log('addon installed (permanent)')
        except Exception as e:  # noqa: BLE001
            # Deliberately fatal. A temp=True install is dropped when Firefox
            # exits, and vm_test.sh always restarts it between phase 1 and
            # phase 2 -- so falling back would guarantee an unresolvable
            # extension UUID in phase 2 instead of failing here, where the
            # actual cause is still visible.
            log('FATAL: permanent addon install failed:', e)
            return 1

        # wait for the extension + experiment to come alive
        deadline = time.time() + 30
        info = None
        while time.time() < deadline:
            info = self.addon_info()
            if info and info.get('isActive'):
                break
            time.sleep(1)
        self.check('P1-active', 'addon is active', bool(info and info.get('isActive')),
                   detail=json.dumps(info))
        time.sleep(3)  # let background.js startup() run

        diag = self.diagnostics('diagnostics-postinstall.json')
        missing = self.missing_api_tab()
        self.check('P1-experiments', 'no missing_api.html tab (experiments alive)',
                   not missing, detail=missing)
        self.check('P1-sheet', 'global browser.css registered',
                   diag.get('sheetRegistered') is True, detail=diag.get('sheetRegistered'))

        # apply the desired settings through the real options page (with
        # retries: the page's module script must have attached its handlers)
        uuid = self.extension_uuid()
        url = f'moz-extension://{uuid}/options/options.html'
        mismatches = ['never-ran']
        for attempt in range(3):
            with self.client.using_context('content'):
                self.client.navigate(url)
                # wait until options.js populated the form (any field non-empty)
                deadline = time.time() + 15
                while time.time() < deadline:
                    ready = self.client.execute_script("""
                        let el = document.getElementById('tabSize');
                        return !!(el && el.value !== '' &&
                                  document.querySelector('.saveOptionsButton'));
                    """)
                    if ready:
                        break
                    time.sleep(0.5)
                self.client.execute_script("""
                    let s = arguments[0];
                    for (let k in s) {
                      let el = document.getElementById(k);
                      if (!el) continue;
                      if (el.type === 'checkbox') el.checked = !!s[k];
                      else el.value = String(s[k]);
                    }
                    document.querySelector('.saveOptionsButton').click();
                    return true;
                """, script_args=[settings])
            time.sleep(3)  # let storage.local writes + applyOptions land
            form = self.read_options_form(list(settings.keys()))
            mismatches = self.settings_match(form, settings)
            if not mismatches:
                break
            log(f'settings attempt {attempt + 1} mismatched, retrying')
        self.check('P1-settings', 'desired settings applied via options page',
                   not mismatches, detail='; '.join(mismatches))

        self.shot('phase1-configured.png')
        ok = self.write_result(1, diag)
        if not ok:
            return 1
        log('phase 1 complete; requesting restart')
        return 75

    # ---------- phase 2 ----------

    def open_tabs(self, n):
        urls = [f'http://127.0.0.1:{self.args.server_port}/site/{i}/' for i in range(n)]
        self.chrome("""
            let win = Services.wm.getMostRecentWindow('navigator:browser');
            for (let u of arguments[0]) {
              win.gBrowser.addTab(u, {
                triggeringPrincipal: Services.scriptSecurityManager.getSystemPrincipal(),
              });
            }
            return win.gBrowser.tabs.length;
        """, [urls])
        # wait until every site tab has its favicon (image attribute)
        deadline = time.time() + 60
        while time.time() < deadline:
            geo = self.geometry()[0]
            site = [t for t in geo['tabs'] if '/site/' in t['url']]
            if len(site) >= n and all(t['image'] for t in site):
                return
            time.sleep(1)
        raise RuntimeError('favicons did not load in time')

    def geometry(self):
        return self.chrome(TAB_GEOMETRY)

    def xdo(self, *args):
        subprocess.run(['xdotool', *[str(a) for a in args]], check=True, timeout=30)

    def drag(self, x1, y1, x2, y2, steps=16):
        self.xdo('mousemove', round(x1), round(y1))
        time.sleep(0.2)
        self.xdo('mousedown', 1)
        time.sleep(0.2)
        for i in range(1, steps + 1):
            self.xdo('mousemove',
                     round(x1 + (x2 - x1) * i / steps),
                     round(y1 + (y2 - y1) * i / steps))
            time.sleep(0.05)
        time.sleep(0.3)
        self.xdo('mouseup', 1)
        time.sleep(1.0)

    def tab_order(self, win=0):
        return [t['url'] for t in self.geometry()[win]['tabs']]

    def drag_reorder_test(self, aid, desc, src_idx, dst_idx, hard):
        """Drag tab src_idx onto the left half of tab dst_idx, expect order change."""
        geo = self.geometry()[0]
        tabs = geo['tabs']
        before = [t['url'] for t in tabs]
        src, dst = tabs[src_idx], tabs[dst_idx]
        self.drag(src['sx'], src['sy'], dst['sx'] - dst['w'] / 4, dst['sy'])
        after = self.tab_order()
        moved_url = before[src_idx]
        try:
            new_idx = after.index(moved_url)
        except ValueError:
            new_idx = -1
        changed = after != before and new_idx != -1
        # tolerant target: landed within +-1 of the drop slot
        near = abs(new_idx - dst_idx) <= 1
        self.check(aid, desc, changed and near, hard=hard,
                   detail=f'moved {src_idx}->{new_idx} (target {dst_idx}); '
                          f'before={before} after={after}')

    # ---------- tab groups (exploratory) ----------

    def group_test(self):
        """Does the wrapped multi-row layout survive a real tab group?"""
        pref_on = self.chrome(
            "return Services.prefs.getBoolPref('browser.tabs.groups.enabled', false);")
        api = self.chrome("""
            let win = Services.wm.getMostRecentWindow('navigator:browser');
            return typeof win.gBrowser.addTabGroup;
        """)
        self.check('G0-pref', 'tab groups enabled and addTabGroup API present',
                   bool(pref_on) and api == 'function',
                   detail=f'pref={pref_on} addTabGroup={api}')
        if not (pref_on and api == 'function'):
            return

        before = self.chrome(GROUP_PROBE)
        (self.out / 'groups-before.json').write_text(
            json.dumps(before, indent=2, default=str))

        res = self.chrome(CREATE_GROUP, [3])
        log('addTabGroup ->', json.dumps(res, default=str)[:400])
        time.sleep(2)
        self.check('G1-create', 'a tab group was created',
                   bool(res.get('created')) and res.get('groupCount', 0) >= 1,
                   detail=json.dumps(res, default=str))

        after = self.chrome(GROUP_PROBE)
        (self.out / 'groups-after.json').write_text(
            json.dumps(after, indent=2, default=str))
        self.shot('phase2-groups.png')
        self.window_shot('phase2-groups-window.png')

        geo = self.geometry()[0]
        site_tabs = [t for t in geo['tabs'] if '/site/' in t['url']]

        # G2: tabs keep their fixed size when some of them live in a group
        bad = [f"{t['url'][-10:]} {t['w']:.0f}x{t['h']:.0f}" for t in site_tabs
               if not (49 <= t['w'] <= 51 and 28 <= t['h'] <= 30)]
        self.check('G2-size', 'tabs keep 50x29 with a group present',
                   not bad, detail=bad)

        # G3: nothing spills out of the tab strip horizontally
        slot = after.get('slot') or {}
        right = slot.get('right')
        overflow = []
        if right is not None:
            for g in after.get('groups', []):
                if g['rect']['right'] > right + 1:
                    overflow.append(
                        f"group right={g['rect']['right']} > strip right {right}")
            for t in site_tabs:
                if t['x'] + t['w'] > right + 1:
                    overflow.append(
                        f"tab {t['url'][-10:]} right={t['x'] + t['w']:.0f} > strip {right}")
        self.check('G3-nooverflow', 'group + tabs stay inside the tab strip width',
                   not overflow, detail=overflow)

        # G4: row structure still quantized (informational -- a group label
        # legitimately adds its own band, so this is evidence, not a verdict)
        rows = sorted({round(t['y']) for t in geo['tabs'] if not t['pinned']})
        diffs = [rows[i + 1] - rows[i] for i in range(len(rows) - 1)]
        self.check('G4-rows', 'tab rows stay quantized with a group present',
                   len(rows) <= 4, hard=False,
                   detail=f'row tops={rows} diffs={diffs}')

        # G5: the group's own tabs -- do they wrap across rows? (informational)
        grp = (after.get('groups') or [{}])[0]
        tr = grp.get('tabRects') or []
        self.check('G5-groupshape', 'group geometry (informational)', True, hard=False,
                   detail=f"rect={grp.get('rect')} display={grp.get('display')} "
                          f"flexWrap={grp.get('flexWrap')} "
                          f"tabRows={sorted({round(r['y']) for r in tr})} "
                          f"labelRect={grp.get('labelRect')} "
                          f"dnd={after.get('dndElements')}")

        # G6: drag still reorders while a group is on the strip
        if self.args.drag:
            order_before = self.tab_order()
            tabs = self.geometry()[0]['tabs']
            src, dst = tabs[len(tabs) - 1], tabs[1]
            self.drag(src['sx'], src['sy'], dst['sx'] - dst['w'] / 4, dst['sy'])
            order_after = self.tab_order()
            self.check('G6-drag', 'drag reorder still works with a group present',
                       order_before != order_after, hard=True,
                       detail=f'before={order_before} after={order_after}')
            self.shot('phase2-groups-drag.png')

        # G7/G8: the group label is one tab row tall and flat, expanded and
        # collapsed (collapsed is where Firefox adds an outline to the pill).
        tab_h = json.loads(Path(self.args.settings).read_text())['minTabHeight']
        self.check_group_label('G7-label', 'expanded', self.chrome(GROUP_PROBE), tab_h)
        self.chrome("""
            let win = Services.wm.getMostRecentWindow('navigator:browser');
            win.document.querySelector('tab-group').collapsed = true;
        """)
        time.sleep(1)
        collapsed = self.chrome(GROUP_PROBE)
        (self.out / 'groups-collapsed.json').write_text(
            json.dumps(collapsed, indent=2, default=str))
        self.shot('phase2-groups-collapsed.png')
        self.check_group_label('G8-label-collapsed', 'collapsed', collapsed, tab_h)
        self.chrome("""
            let win = Services.wm.getMostRecentWindow('navigator:browser');
            win.document.querySelector('tab-group').collapsed = false;
        """)

    def check_group_label(self, aid, state, probe, tab_h):
        grp = (probe.get('groups') or [{}])[0]
        box, st = grp.get('labelRect'), grp.get('labelStyle')
        row_tops = {round(t['y']) for t in self.geometry()[0]['tabs']}
        bad = []
        if not box or not st:
            bad.append('no label measured')
        else:
            for name, r in (('container', box), ('label', st['labelRect'])):
                if abs(r['h'] - tab_h) > 0.5:
                    bad.append(f'{name} h={r["h"]} != tab height {tab_h}')
            if round(box['y']) not in row_tops:
                bad.append(f'label top {box["y"]} is not a tab row top {sorted(row_tops)}')
            if st['containerMargin'] != '0px 0px 0px 0px':
                bad.append(f'container margin {st["containerMargin"]}')
            if st['labelOutline'] != 'none' or st['labelBoxShadow'] != 'none':
                bad.append(f'outline={st["labelOutline"]} box-shadow={st["labelBoxShadow"]}')
            if st['labelRadius'] != '0px' or st['labelBorder'] != '0px':
                bad.append(f'radius={st["labelRadius"]} border={st["labelBorder"]}')
        self.check(aid, f'{state} group label is one flat {tab_h}px tab row', not bad,
                   detail=bad or f'rect={box} style={st}')


    # ---------- overflow: more rows than maxTabRows shows ----------

    def strip(self):
        return self.chrome(STRIP)

    def tab_rect(self, i):
        return self.chrome(TAB_RECT, [i])

    def select_tabs(self, i, pair=False):
        self.chrome(SELECT_TABS, [i, pair])
        time.sleep(0.8)

    def visible_rows(self, s):
        """Indices of fully visible tabs, grouped by row, top row first."""
        rows = {}
        for i, top in s['visible']:
            rows.setdefault(top, []).append(i)
        return [rows[k] for k in sorted(rows)]

    def drag_path(self, points, release=True):
        """Press at points[0], move through the rest. A point may carry a 3rd
        element: seconds to rest there without moving (Gecko sends no dragover
        while the pointer rests, which is what the autoscroll timer is for)."""
        x0, y0 = points[0][:2]
        self.xdo('mousemove', round(x0), round(y0))
        time.sleep(0.2)
        self.xdo('mousedown', 1)
        time.sleep(0.2)
        for p in points[1:]:
            self.xdo('mousemove', round(p[0]), round(p[1]))
            time.sleep(p[2] if len(p) > 2 else 0.05)
        if release:
            time.sleep(0.3)
            self.xdo('mouseup', 1)
            time.sleep(1.2)

    def glide(self, a, b, steps=12):
        """Intermediate points from a to b (b included, a excluded)."""
        return [(a[0] + (b[0] - a[0]) * k / steps, a[1] + (b[1] - a[1]) * k / steps)
                for k in range(1, steps + 1)]

    def bottom_row_drop(self, aid, desc, yfrac, pair=False, dip=False, scrollbar=False):
        """From the top of the list, drag tab 3 (with tab 4 if pair) onto the
        left part of a tab in the bottom visible row, at yfrac of its height
        from its centre, while rows are hidden below. It must land there, and
        the list must not scroll. With dip, the path first touches the bottom
        scroll band for ~150 ms, shorter than the dwell. With scrollbar, also
        check the list's scrollbar is hidden during the drag and back after."""
        self.select_tabs(1)
        self.select_tabs(3, pair)
        s0 = self.strip()
        last_row = self.visible_rows(s0)[-1]
        dst = last_row[len(last_row) // 2]
        order0 = self.tab_order()
        src, tgt = self.tab_rect(3), self.tab_rect(dst)
        a = (src['sx'], src['sy'])
        b = (tgt['sx'] - tgt['w'] / 4, tgt['sy'] + yfrac * tgt['h'])
        path = [a]
        if dip:
            band = (b[0], s0['isy'] + s0['bottom'] - 3)
            path += self.glide(a, band) + [band, band] + self.glide(band, b, 6)
        else:
            path += self.glide(a, b, 16)
        self.drag_path(path, release=False)
        time.sleep(0.3)
        mid = self.strip()
        at_release = mid['scrollTop']
        self.xdo('mouseup', 1)
        time.sleep(1.2)
        after = self.strip()
        order1 = self.tab_order()
        a_i = order1.index(order0[3])
        b_i = order1.index(order0[4])
        ok = (abs(a_i - dst) <= 2 and at_release == s0['scrollTop']
              and (not pair or b_i == a_i + 1))
        self.check(aid, desc, ok,
                   detail=f'tab3 -> {a_i}' + (f', tab4 -> {b_i}' if pair else '')
                          + f'; target {dst}; scrollTop {s0["scrollTop"]} -> {at_release} '
                          f'at release; rows {s0["rowTops"]}, strip bottom {s0["bottom"]}')
        if scrollbar:
            # Gecko drag-scrolls only containers that show a scrollbar
            self.check('O4d-scrollbar-hidden-in-drag',
                       "the tab list's scrollbar is hidden while a drag is over it",
                       mid['dragging'] and mid['scrollbarWidth'] == 'none',
                       detail=f'before: {s0["scrollbarWidth"]}, during: '
                              f'{mid["scrollbarWidth"]} (attr {mid["dragging"]})')
            self.check('O4e-scrollbar-back', 'the scrollbar comes back when the drag ends',
                       not after['dragging'] and after['scrollbarWidth'] == s0['scrollbarWidth'],
                       detail=f'before: {s0["scrollbarWidth"]}, after: {after["scrollbarWidth"]} '
                              f'(attr {after["dragging"]})')
            # Classic (non-overlay) scrollbars take width, so hiding one could
            # re-wrap the rows mid-drag; overlay scrollbars (the default on
            # Linux, Windows 11 and macOS) take none.
            self.check('O4f-no-layout-shift', 'hiding the scrollbar does not change the row width',
                       mid['clientWidth'] == s0['clientWidth'], hard=False,
                       detail=f'clientWidth {s0["clientWidth"]} -> {mid["clientWidth"]}')
        self.select_tabs(1)

    def overflow_test(self, settings):
        max_rows = settings.get('maxTabRows', 2)
        urls = [f'http://127.0.0.1:{self.args.server_port}/site/{i}/' for i in range(12, 32)]
        self.chrome("""
            let win = Services.wm.getMostRecentWindow('navigator:browser');
            for (let u of arguments[0]) win.gBrowser.addTab(u, {
              triggeringPrincipal: Services.scriptSecurityManager.getSystemPrincipal()});
        """, [urls])
        time.sleep(5)
        self.select_tabs(1)

        # O1: rows beyond maxTabRows scroll; exactly maxTabRows rows show
        s = self.strip()
        vis_rows = self.visible_rows(s)
        self.check('O1-overflow',
                   f'{s["n"]} tabs: more rows than maxTabRows={max_rows}, {max_rows} visible',
                   len(s['rowTops']) > max_rows and s['scrollHeight'] > s['clientHeight']
                   and len(vis_rows) == max_rows
                   and abs(s['clientHeight'] - max_rows * s['pitch']) <= 4,
                   detail=json.dumps(s))
        self.shot('overflow-rows.png')

        # O2: selecting a tab in a hidden row scrolls it into view, row-snapped
        last = s['n'] - 1
        self.select_tabs(last)
        s2 = self.strip()
        r = self.tab_rect(last)
        pitch = s2['pitch'] or 1
        snapped = abs(s2['scrollTop'] / pitch - round(s2['scrollTop'] / pitch)) < 0.05
        self.check('O2-select-into-view',
                   'selecting the last (hidden) tab scrolls it into view, on a row boundary',
                   s2['scrollTop'] > 0 and snapped and r['y'] >= s2['top'] - 1
                   and r['y'] + r['h'] <= s2['bottom'] + 1,
                   detail=f'tab={r} strip={s2}')
        self.select_tabs(1)
        s3 = self.strip()
        self.check('O2b-select-back', 'selecting the first tab scrolls back to the top',
                   s3['scrollTop'] == 0, detail=json.dumps(s3))

        # O3: the wheel scrolls the rows and does not switch tabs
        r = self.tab_rect(2)
        self.xdo('mousemove', round(r['sx']), round(r['sy']))
        time.sleep(0.3)
        self.xdo('click', 5)
        time.sleep(1.2)
        down = self.strip()
        self.xdo('click', 4)
        time.sleep(1.2)
        up = self.strip()
        self.check('O3-wheel', 'wheel scrolls the tab rows down and back; selection unchanged',
                   down['scrollTop'] > s3['scrollTop'] and up['scrollTop'] < down['scrollTop']
                   and s3['selected'] == down['selected'] == up['selected'],
                   detail=f'scrollTop {s3["scrollTop"]} -> {down["scrollTop"]} -> '
                          f'{up["scrollTop"]}; selected {s3["selected"]},{down["selected"]},'
                          f'{up["selected"]}')

        if self.args.drag:
            # O4: drops on the bottom visible row stay there (the autoscroll
            # band used to cover its whole lower half, with no delay)
            self.bottom_row_drop('O4-drop-bottom-row',
                                 'drop on the centre of the bottom visible row lands there', 0.0,
                                 scrollbar=True)
            self.bottom_row_drop('O4b-drop-bottom-row-low',
                                 'drop on the lower part of the bottom visible row lands there',
                                 0.25)
            self.bottom_row_drop('O4c-band-passthrough',
                                 'brushing the scroll band on the way does not scroll', 0.0,
                                 dip=True)
            self.bottom_row_drop('O5-multiselect-drag',
                                 'two selected tabs dropped on the bottom row move together',
                                 0.0, pair=True)

            # O6: resting in the bottom band scrolls into hidden rows, and a
            # drop there lands in a row that was hidden when the drag began
            self.select_tabs(1)
            s0 = self.strip()
            last_vis = max(i for i, _ in s0['visible'])
            order0 = self.tab_order()
            src = self.tab_rect(2)
            a = (src['sx'], src['sy'])
            band = (src['sx'], s0['isy'] + s0['bottom'] - 3)
            self.drag_path([a] + self.glide(a, band) + [(band[0], band[1], 1.5)],
                           release=False)
            rested = self.strip()['scrollTop']
            drop = (s0['isx'] + s0['left'] + 3 * 50 + 8,
                    s0['isy'] + s0['bottom'] - s0['pitch'] * 0.75)
            for p in self.glide(band, drop, 4):
                self.xdo('mousemove', round(p[0]), round(p[1]))
                time.sleep(0.05)
            time.sleep(0.3)
            self.xdo('mouseup', 1)
            time.sleep(1.2)
            order1 = self.tab_order()
            new_i = order1.index(order0[2])
            pitch = s0['pitch'] or 1
            self.check('O6-autoscroll-down',
                       'resting in the bottom band scrolls whole rows; the drop lands in a '
                       'formerly hidden row',
                       rested >= pitch - 1 and abs(rested / pitch - round(rested / pitch)) < 0.05
                       and new_i > last_vis and len(order1) == len(order0),
                       detail=f'scrollTop 0 -> {rested} after 1.5 s at rest (pitch {pitch}); '
                              f'tab 2 -> {new_i}, last visible before {last_vis}')
            self.shot('overflow-autoscroll.png')

            # O6b: the same upwards, from the bottom of the list
            self.select_tabs(len(order1) - 1)
            s0 = self.strip()
            first_vis = min(i for i, _ in s0['visible'])
            last_row = self.visible_rows(s0)[-1]
            src_i = last_row[len(last_row) // 2]
            order0 = self.tab_order()
            src = self.tab_rect(src_i)
            a = (src['sx'], src['sy'])
            band = (src['sx'], s0['isy'] + s0['top'] + 3)
            self.drag_path([a] + self.glide(a, band) + [(band[0], band[1], 1.5)],
                           release=False)
            rested = self.strip()['scrollTop']
            drop = (s0['isx'] + s0['left'] + 3 * 50 + 8, s0['isy'] + s0['top'] + s0['pitch'] / 2)
            for p in self.glide(band, drop, 4):
                self.xdo('mousemove', round(p[0]), round(p[1]))
                time.sleep(0.05)
            time.sleep(0.3)
            self.xdo('mouseup', 1)
            time.sleep(1.2)
            order1 = self.tab_order()
            new_i = order1.index(order0[src_i])
            self.check('O6b-autoscroll-up',
                       'resting in the top band scrolls up; the drop lands in a formerly '
                       'hidden row',
                       rested <= s0['scrollTop'] - pitch + 1 and new_i < first_vis,
                       detail=f'scrollTop {s0["scrollTop"]} -> {rested} after 1.5 s at rest; '
                              f'tab {src_i} -> {new_i}, first visible before {first_vis}')

            # O7: a link dragged from a page onto the bottom row opens there
            link = f'http://127.0.0.1:{self.args.server_port}/site/99/'
            page = ('data:text/html,<a href="%s" style="position:fixed;inset:0;display:block;'
                    'font-size:80px;background:%%23ddf">LINK</a>' % link)
            self.chrome("""
                let win = Services.wm.getMostRecentWindow('navigator:browser');
                win.gBrowser.selectedTab = win.gBrowser.addTab(arguments[0], {
                  triggeringPrincipal: Services.scriptSecurityManager.getSystemPrincipal()});
            """, [page])
            time.sleep(2.5)
            order0 = self.tab_order()
            s0 = self.strip()
            box = self.chrome("""
                let win = Services.wm.getMostRecentWindow('navigator:browser');
                let r = win.gBrowser.selectedBrowser.getBoundingClientRect();
                return [win.mozInnerScreenX + r.x + r.width / 2,
                        win.mozInnerScreenY + r.y + r.height / 2];
            """)
            row = [i for i in self.visible_rows(s0)[-1] if i != s0['selected']]
            dst = row[len(row) // 2]
            tgt = self.tab_rect(dst)
            b = (tgt['sx'] - tgt['w'] * 0.4, tgt['sy'])
            self.drag_path([box] + self.glide(box, b, 24))
            time.sleep(1)
            order1 = self.tab_order()
            idx = order1.index(link) if link in order1 else -1
            self.check('O7-link-drop', 'a link dropped between bottom-row tabs opens there',
                       len(order1) == len(order0) + 1 and idx != -1 and abs(idx - dst) <= 1,
                       detail=f'new tab at {idx}, target {dst}, '
                              f'count {len(order0)} -> {len(order1)}')

        # O8: disabling takes every hook out; enabling puts them back
        before = self.chrome(PATCH_STATE)
        res = self.chrome_async(ADDON_TOGGLE, [False, ADDON_ID])
        time.sleep(2)
        off = self.chrome(PATCH_STATE)
        self.check('O8-disable', 'disabling the add-on removes every hook and the multi-row layout',
                   res.get('ok') and not off['dndPatched'] and not off['dropIndexIsPaxmod']
                   and not off['selectPatched'] and not off['dragScroll'] and off['rows'] == 1,
                   detail=f'before={before} toggle={res} after={off}')
        self.shot('overflow-disabled.png')
        res = self.chrome_async(ADDON_TOGGLE, [True, ADDON_ID])
        time.sleep(4)
        on = self.chrome(PATCH_STATE)
        self.check('O8b-reenable', 'enabling it again restores the hooks, wrapping and tab size',
                   res.get('ok') and on['dndPatched'] and on['dropIndexIsPaxmod']
                   and on['selectPatched'] and on['dragScroll'] and on['part'] == 'items-wrapper'
                   and on['rows'] > max_rows and on['lastTab'] == before['lastTab'],
                   detail=f'toggle={res} state={on} before={before}')
        if self.args.drag:
            self.select_tabs(1)
            self.drag_reorder_test('O8c-drag-after-reenable',
                                   'same-row drag reorder after re-enabling', 2, 6, hard=True)

    def phase2(self):
        settings = json.loads(Path(self.args.settings).read_text())
        self.connect()
        diag = self.diagnostics('diagnostics-phase2.json')

        # S1: persistence across restart
        form = self.read_options_form(list(settings.keys()))
        mismatches = self.settings_match(form, settings)
        self.check('S1-persist', 'settings persisted across restart',
                   not mismatches, detail='; '.join(mismatches))

        missing = self.missing_api_tab()
        self.check('A1-experiments', 'no missing_api.html tab', not missing,
                   detail=missing)

        # shrink the window so the tabs must wrap: ~10 x 50px per row
        self.chrome("""
            let win = Services.wm.getMostRecentWindow('navigator:browser');
            win.moveTo(0, 0);
            win.resizeTo(520, 760);
            return [win.outerWidth, win.outerHeight];
        """)
        time.sleep(1)

        self.open_tabs(self.args.tabs)
        time.sleep(3)
        self.shot('phase2-tabs.png')
        self.window_shot('phase2-window.png')

        geo = self.geometry()[0]
        site_tabs = [t for t in geo['tabs'] if '/site/' in t['url']]
        all_tabs = geo['tabs']

        # A2: tab size 50x29
        bad_size = [f"{t['url'][-10:]} {t['w']:.0f}x{t['h']:.0f}" for t in site_tabs
                    if not (49 <= t['w'] <= 51 and 28 <= t['h'] <= 30)]
        self.check('A2-size', 'every site tab is 50px x 29px', not bad_size,
                   detail=bad_size)

        # A3: exactly 2 rows
        rows = sorted({round(t['y']) for t in all_tabs if not t['pinned']})
        self.check('A3-rows', f'{len(all_tabs)} tabs wrap into exactly 2 rows',
                   len(rows) == 2, detail=f'row tops: {rows}')

        # A4: label text not visible
        wide_labels = [f"{t['url'][-10:]} labelW={t['labelW']}" for t in site_tabs
                       if t['labelW'] is not None and t['labelW'] > 12]
        self.check('A4-icononly', 'tab labels are not visible (icon-only)',
                   not wide_labels, detail=wide_labels)

        # A5: dynamic per-favicon colors
        control = next((t['color'] for t in all_tabs if 'about:blank' in t['url']), None)
        colors = [t['color'] for t in site_tabs if t['color']]
        distinct = set(colors)
        self.check('A5-colors',
                   'site tabs got distinct favicon-derived label colors',
                   len(distinct) >= 6 and (control is None or
                                           all(c != control for c in distinct)),
                   detail=f'distinct={len(distinct)} control={control} colors={sorted(distinct)}')

        if self.args.drag:
            # A6: same-row reorder (both endpoints in row 1)
            self.drag_reorder_test('A6-drag-samerow',
                                   'drag reorder within the same row', 2, 6, hard=True)
            self.shot('phase2-drag-samerow.png')
            # A7: cross-row reorder (row 1 -> row 2)
            n = len(self.tab_order())
            self.drag_reorder_test('A7-drag-crossrow',
                                   'drag reorder across rows', 1, n - 2, hard=True)
            self.shot('phase2-drag-crossrow.png')

        # A8: pinned tabs
        try:
            self.chrome("""
                let win = Services.wm.getMostRecentWindow('navigator:browser');
                win.gBrowser.pinTab(win.gBrowser.tabs[win.gBrowser.tabs.length - 1]);
                win.gBrowser.pinTab(win.gBrowser.tabs[win.gBrowser.tabs.length - 1]);
                return true;
            """)
            time.sleep(2)
            geo = self.geometry()[0]
            pinned = [t for t in geo['tabs'] if t['pinned']]
            unpinned = [t for t in geo['tabs'] if not t['pinned']]
            container = self.chrome("""
                let win = Services.wm.getMostRecentWindow('navigator:browser');
                let pc = win.document.getElementById('pinned-tabs-container');
                if (!pc) return null;
                let r = pc.getBoundingClientRect();
                let asb = win.document.getElementById('tabbrowser-arrowscrollbox');
                let slot = asb.shadowRoot.querySelector('scrollbox > slot');
                let sr = slot.getBoundingClientRect();
                // deepest descendant bottom of a second-row tab (overflow source)
                let unp = [...win.gBrowser.tabs].filter(t => !t.pinned);
                let deep = null;
                let rowTab = unp.map(t => [t, t.getBoundingClientRect()])
                                .sort((a, b) => b[1].y - a[1].y)[0];
                if (rowTab) {
                  let maxBot = -1e9;
                  let walk = el => {
                    let rr = el.getBoundingClientRect();
                    if (rr.bottom > maxBot) { maxBot = rr.bottom; deep = el.className || el.tagName; }
                    for (let c of el.children) walk(c);
                  };
                  walk(rowTab[0]);
                  deep = {maxBottom: Math.round(maxBot * 10) / 10, el: String(deep).slice(0, 40),
                          tabBottom: Math.round(rowTab[1].bottom * 10) / 10};
                }
                return {x: r.x, y: r.y, w: r.width, h: r.height,
                        children: pc.childElementCount,
                        slotY: Math.round(sr.y * 10) / 10,
                        slotScrollTop: slot.scrollTop,
                        slotScrollH: slot.scrollHeight,
                        slotClientH: slot.clientHeight,
                        deep: deep};
            """)
            sane = (len(pinned) == 2
                    and all(t['w'] > 5 and t['h'] > 5 for t in pinned)
                    and all(p['y'] <= min(u['y'] for u in unpinned) + 1 for p in pinned))
            overlap = any(abs(p['x'] - u['x']) < 1 and abs(p['y'] - u['y']) < 1
                          for p in pinned for u in unpinned)
            self.check('A8-pinned', 'pinned tabs lay out sanely (first row start, no overlap)',
                       sane and not overlap,
                       detail=f'sane={sane} overlap={overlap} '
                              f'pinned={[(t["x"], t["y"], t["w"], t["h"]) for t in pinned]} '
                              f'unpinned[:4]={[(t["x"], t["y"]) for t in unpinned[:4]]} '
                              f'container={container}')
            # A8c: with the containers dissolved, later rows should begin at
            # x=0 (under the pinned tabs) instead of at the pinned container's
            # right edge.
            row_tops = sorted({round(t['y']) for t in geo['tabs']})
            first_row = row_tops[0] if row_tops else 0
            later = [t for t in unpinned if round(t['y']) > first_row]
            pinned_w = sum(t['w'] for t in pinned)
            min_x = min((t['x'] for t in later), default=None)
            self.check('A8c-pinned-flow',
                       'later rows flow under the pinned tabs',
                       min_x is not None and min_x < pinned_w - 1, hard=True,
                       detail=f'pinnedWidth={pinned_w} minX_on_later_rows={min_x} '
                              f'rowTops={row_tops} laterRowTabs={len(later)}')
            self.shot('phase2-pinned.png')
            if self.args.drag and len(pinned) == 2:
                # Reordering among pinned tabs must SWAP them and must not
                # unpin anything. A bare `before != after` also passes when the
                # drag silently unpins the tab and drops it among the unpinned
                # ones, which is exactly the bug this now catches.
                geo_b = self.geometry()[0]
                pinned_b = [t for t in geo_b['tabs'] if t['pinned']]
                urls_b = [t['url'] for t in pinned_b]
                order_before = [t['url'] for t in geo_b['tabs']]
                p0, p1 = pinned_b
                self.drag(p0['sx'], p0['sy'], p1['sx'] + p1['w'] / 3, p1['sy'])
                geo_a = self.geometry()[0]
                pinned_a = [t for t in geo_a['tabs'] if t['pinned']]
                urls_a = [t['url'] for t in pinned_a]
                order_after = [t['url'] for t in geo_a['tabs']]
                still_pinned = len(pinned_a) == 2 and set(urls_a) == set(urls_b)
                swapped = urls_a == list(reversed(urls_b))
                self.check('A8b-pinned-drag',
                           'pinned drag swaps the pinned pair and unpins nothing',
                           still_pinned and swapped, hard=True,
                           detail=f'pinnedBefore={urls_b} pinnedAfter={urls_a} '
                                  f'stillPinned={still_pinned} swapped={swapped} '
                                  f'orderBefore={order_before[:4]} '
                                  f'orderAfter={order_after[:4]}')
            # unpin again
            self.chrome("""
                let win = Services.wm.getMostRecentWindow('navigator:browser');
                for (let t of [...win.gBrowser.tabs].filter(t => t.pinned)) {
                  win.gBrowser.unpinTab(t);
                }
                return true;
            """)
            time.sleep(1)
        except Exception as e:  # noqa: BLE001
            self.check('A8-pinned', 'pinned tabs lay out sanely', False, detail=e)

        # A9: window combining (drag a tab into a second window)
        if self.args.drag:
            try:
                self.chrome("""
                    let win = Services.wm.getMostRecentWindow('navigator:browser');
                    win.OpenBrowserWindow();
                    return true;
                """)
                deadline = time.time() + 30
                while time.time() < deadline:
                    wins = self.geometry()
                    if len(wins) >= 2 and wins[-1]['tabs']:
                        break
                    time.sleep(1)
                # position the new window beside the first
                self.chrome("""
                    let wins = [...Services.wm.getEnumerator('navigator:browser')];
                    let main = wins.reduce((a, b) =>
                      a.gBrowser.tabs.length >= b.gBrowser.tabs.length ? a : b);
                    for (let w of wins) {
                      if (w === main) { w.moveTo(0, 0); w.resizeTo(520, 760); }
                      else { w.moveTo(560, 0); w.resizeTo(520, 760); }
                    }
                    return wins.length;
                """)
                time.sleep(2)
                wins = self.geometry()
                main_i = max(range(len(wins)), key=lambda i: len(wins[i]['tabs']))
                other_i = [i for i in range(len(wins)) if i != main_i][0]
                main, other = wins[main_i], wins[other_i]
                src = [t for t in main['tabs'] if '/site/' in t['url']][3]
                dst = other['tabs'][0]
                n_main, n_other = len(main['tabs']), len(other['tabs'])
                self.shot('phase2-twowin-before.png')
                self.drag(src['sx'], src['sy'], dst['sx'] + dst['w'] / 3, dst['sy'])
                time.sleep(1)
                wins2 = self.geometry()
                counts = sorted(len(w['tabs']) for w in wins2)
                expect = sorted([n_main - 1, n_other + 1])
                moved = (len(wins2) == 2 and counts == expect
                         and any(t['url'] == src['url'] for t in
                                 wins2[0]['tabs'] + wins2[1]['tabs']))
                # verify the tab actually landed in the OTHER window
                landed = any(t['url'] == src['url'] for w_i, w in enumerate(wins2)
                             if len(w['tabs']) == n_other + 1 for t in w['tabs'])
                self.check('A9-combine', 'drag tab into another window adopts it',
                           moved and landed, hard=True,
                           detail=f'counts before=({n_main},{n_other}) after={counts} '
                                  f'expected={expect}')
                self.shot('phase2-twowin-after.png')
                # close the extra window (the one that is not the biggest now)
                self.chrome("""
                    let wins = [...Services.wm.getEnumerator('navigator:browser')];
                    let main = wins.reduce((a, b) =>
                      a.gBrowser.tabs.length >= b.gBrowser.tabs.length ? a : b);
                    for (let w of wins) if (w !== main) w.close();
                    return true;
                """)
                time.sleep(1)
            except Exception as e:  # noqa: BLE001
                self.check('A9-combine', 'drag tab into another window adopts it',
                           False, detail=e)

        if self.args.groups:
            try:
                self.group_test()
            except Exception as e:  # noqa: BLE001
                self.check('G-infra', 'tab group test block', False, detail=repr(e))

        # Last: it adds tabs, reorders them, and disables/enables the add-on.
        if self.args.overflow:
            try:
                self.overflow_test(settings)
            except Exception as e:  # noqa: BLE001
                self.check('O-infra', 'overflow test block', False, detail=repr(e))

        self.shot('phase2-final.png')
        ok = self.write_result(2, diag)
        return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--phase', type=int, required=True, choices=[1, 2])
    ap.add_argument('--xpi', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--settings', required=True)
    ap.add_argument('--tabs', type=int, default=12)
    ap.add_argument('--drag', action='store_true')
    ap.add_argument('--groups', action='store_true')
    ap.add_argument('--overflow', action='store_true')
    ap.add_argument('--port', type=int, default=2828)
    ap.add_argument('--server-port', type=int, default=8017)
    args = ap.parse_args()

    Path(args.out).mkdir(parents=True, exist_ok=True)
    d = Driver(args)
    try:
        rc = d.phase1() if args.phase == 1 else d.phase2()
    except Exception as e:  # noqa: BLE001
        log('INFRA ERROR:', repr(e))
        d.check('infra', 'driver infrastructure', False, detail=repr(e))
        d.write_result(args.phase)
        rc = 2
    sys.exit(rc)


if __name__ == '__main__':
    main()
