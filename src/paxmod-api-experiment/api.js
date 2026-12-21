'use strict'

var wm = Cc['@mozilla.org/appshell/window-mediator;1'].getService(Ci.nsIWindowMediator)

var listener = {
  onOpenWindow(xulWin) {
    let win = xulWin.docShell.domWindow
    win.addEventListener('load', () => {
      if (win.document.documentElement.getAttribute('windowtype') != 'navigator:browser') {
        return
      }
      patch(win)
    }, { once: true })
  }
}

// nsIWindowMediator appends listeners without deduplicating, and unload()
// removes only one -- so load() must never register twice.
var loaded = false

function load() {
  if (loaded) {
    return
  }
  loaded = true
  for (let win of wm.getEnumerator('navigator:browser')) {
    patch(win)
  }
  wm.addListener(listener)
}

function unload() {
  if (!loaded) {
    return
  }
  loaded = false
  // Deregister FIRST: if a later unpatch throws, no listener survives to keep
  // patching new windows after the extension is gone.
  wm.removeListener(listener)
  for (let win of wm.getEnumerator('navigator:browser')) {
    try {
      unpatch(win)
    } catch (e) {
      console.warn('Paxmod: unpatch failed for a window: ' + e)
    }
  }
}

// The prototype of this window's TabDragAndDrop class, or null. Up to Nightly
// 160 drag-and-drop.js was a plain script that assigned window.TabDragAndDrop.
// From 164 it is the ES module drag-and-drop.mjs, whose class is imported by
// tabs.mjs and never reaches the window; the one handle left is the instance
// the tab strip creates for itself, tabbrowser-tabs.tabDragAndDrop (present
// in both). Ask the instance first, so one code path serves old and new.
function dragAndDropProto(win) {
  let tabsEl = win.document.getElementById('tabbrowser-tabs')
  let dnd = tabsEl && tabsEl.tabDragAndDrop
  if (dnd) {
    return Object.getPrototypeOf(dnd)
  }
  return win.TabDragAndDrop ? win.TabDragAndDrop.prototype : null
}

// The live state object of the drag of `item` (dropElement, dropBefore,
// movingTabs, ...), which the native drop reads back. Up to 160 it hung off
// the dragged item as item._dragData; 164 moved it into a private WeakMap of
// TabDragAndDrop and exposes it only through getDragData(item).
function dragDataOf(dnd, item) {
  if (typeof dnd.getDragData == 'function') {
    return dnd.getDragData(item)
  }
  return item._dragData
}

// Multi-row replacement for TabDragAndDrop._getDropIndex: pick the insertion
// point by row (screenY) first, then by horizontal middle within the row.
// Indexes are elementIndex values (they span the pinned container, tab group
// labels and the regular tabs), so the native handle_drop/moveTabTo/adoptTab
// consumers keep working. (LTR only, like the rest of Paxmod's row math.)
function rowAwareDropIndex(dnd, event) {
  let all = dnd._tabbrowserTabs.dragAndDropElements
  if (!all.length) {
    return 0
  }
  // Only consider elements in the dragged tab's own stratum (pinned vs
  // unpinned), mirroring what the native _animateTabMove does with its
  // slice(isPinned ? 0 : numPinned, ...). Scanning all elements lets a pinned
  // drag resolve to an unpinned slot, which native handle_drop turns into an
  // unpin.
  let items = all
  let dragged = event.dataTransfer &&
    event.dataTransfer.mozGetDataAt('application/x-moz-tabbrowser-tab', 0)
  if (dragged) {
    let numPinned = 0
    while (numPinned < all.length && all[numPinned].pinned) {
      numPinned++
    }
    let stratum = dragged.pinned ? all.slice(0, numPinned) : all.slice(numPinned)
    if (stratum.length) {
      items = stratum
    }
  }
  for (let item of items) {
    let rect = item.getBoundingClientRect()
    if (event.screenY < item.screenY) {
      // Cursor is above this item's row: insert before it (this is the first
      // item of the next row when leaving the previous row's tail).
      return item.elementIndex
    }
    if (event.screenY < item.screenY + rect.height &&
        event.screenX < item.screenX + rect.width / 2) {
      // Cursor is in this item's row, left of its middle.
      return item.elementIndex
    }
  }
  return items[items.length - 1].elementIndex + 1
}

// Vertical distance from one tab row to the next. That is the tab's border
// box PLUS its vertical margins, and getBoundingClientRect() reports only the
// border box -- so with a non-zero --tab-margin-block (i.e. whenever the
// compact override is off) the height alone under-measures the pitch and
// snapping drifts further off with every row. Measure the real thing from the
// first two rows; the height is only a fallback for the single-row case,
// where nothing can be scrolled anyway.
function rowPitch(root) {
  let tabs = root.querySelectorAll('tab.tabbrowser-tab')
  if (!tabs.length) {
    return 0
  }
  let firstTop = tabs[0].getBoundingClientRect().top
  for (let tab of tabs) {
    let top = tab.getBoundingClientRect().top
    if (top > firstTop) {
      return top - firstTop
    }
  }
  return tabs[0].getBoundingClientRect().height
}

// The wrapped tab list always carries a few px of phantom scrollable slack
// (slot.scrollHeight > clientHeight even when every row fits), and drag or
// scrollIntoView operations can park the list scrolled by that slack, leaving
// all rows vertically shifted. Snap the scroll position to whole rows.
function snapRowScroll(tabsEl) {
  try {
    // With the containers dissolved, #tabbrowser-tabs itself scrolls; fall
    // back to the old slot scroller if that is not the case.
    let slot = tabsEl.scrollHeight > tabsEl.clientHeight
      ? tabsEl
      : tabsEl.arrowScrollbox.shadowRoot.querySelector('scrollbox > slot')
    if (!slot || slot.scrollTop === 0) {
      return
    }
    let rowH = rowPitch(tabsEl)
    if (rowH > 0) {
      slot.scrollTop = Math.round(slot.scrollTop / rowH) * rowH
    }
  } catch (e) {
    console.warn('Paxmod: snapRowScroll failed: ' + e)
  }
}

// Scrolling the wrapped tab list during a drag.
//
// Gecko itself scrolls any scroll container that shows a scrollbar by 20px on
// every dragover within 20 device px of its edge. On the wrapped list that edge
// covers most of the top and bottom visible rows (29px each by default), and
// dragover arrives every ~50ms while the pointer moves: a tab dropped on the
// centre of the bottom visible row, with rows hidden below, scrolled the list
// to its end and landed two rows further down. Gecko skips containers without
// a scrollbar (measured: no scroll at all with scrollbar-width: none), so the
// list's scrollbar is hidden while a drag is over it -- browser.css keys that
// on [paxmod-dragging] -- and comes back when the drag ends.
//
// In its place: resting the pointer in a thin band at the top or bottom edge
// of the list scrolls it one row at a time, after a short dwell. The band
// reaches a little past the edge, so overshooting onto the toolbar below still
// scrolls. The steps run off a timer rather than off dragover, because Gecko
// sends no dragover while the pointer rests (measured on Linux: none in 2 s at
// rest, one per ~54 ms in motion). Motion outside the band, a drop, the end of
// the drag, or reaching the end of the list stops it; each step also checks
// that a drag is still in progress, for drags that end in another window.
var DRAG_SCROLL_BAND = 8      // px inside the edge of the list
var DRAG_SCROLL_OUTSIDE = 16  // px past the edge that still count
var DRAG_SCROLL_DWELL = 400   // ms resting in the band before the first step
var DRAG_SCROLL_STEP = 200    // ms between steps
var DRAGGING_ATTR = 'paxmod-dragging'

var dragService = Cc['@mozilla.org/widget/dragservice;1'].getService(Ci.nsIDragService)

function dragAutoScroll(win, tabsEl) {
  let dir = 0
  let since = 0
  let timer = null
  let watchdog = null

  function stop() {
    dir = 0
    if (timer !== null) {
      win.clearInterval(timer)
      timer = null
    }
  }

  // A drag is over the list: hide its scrollbar, and flush layout right away
  // so that Gecko's own drag scroll, which runs after the listeners of this
  // very dragover, already finds no scrollbar.
  function begin() {
    if (tabsEl.hasAttribute(DRAGGING_ATTR)) {
      return
    }
    tabsEl.setAttribute(DRAGGING_ATTR, 'true')
    tabsEl.getBoundingClientRect()
    watchdog = win.setInterval(() => {
      if (!dragging()) {
        end()
      }
    }, 500)
  }

  function end() {
    stop()
    if (watchdog !== null) {
      win.clearInterval(watchdog)
      watchdog = null
    }
    tabsEl.removeAttribute(DRAGGING_ATTR)
  }

  function dragging() {
    try {
      return !!dragService.getCurrentSession(win)
    } catch (e) {
      // Cannot tell: rely on drop/dragend and the end of the list.
      return true
    }
  }

  function tick() {
    if (!dragging()) {
      stop()
      return
    }
    if (Date.now() - since < DRAG_SCROLL_DWELL) {
      return
    }
    let before = tabsEl.scrollTop
    let rowH = rowPitch(tabsEl)
    if (rowH) {
      tabsEl.scrollTop = before + dir * rowH
    }
    if (tabsEl.scrollTop == before) {
      // At the end of the list, or nothing to scroll.
      stop()
    }
  }

  function bandDirection(event) {
    let rect = tabsEl.getBoundingClientRect()
    let x = event.clientX
    let y = event.clientY
    if (x < rect.left || x > rect.right ||
        y < rect.top - DRAG_SCROLL_OUTSIDE || y > rect.bottom + DRAG_SCROLL_OUTSIDE) {
      return 0
    }
    begin()
    if ((y >= rect.top + DRAG_SCROLL_BAND && y <= rect.bottom - DRAG_SCROLL_BAND) ||
        tabsEl.scrollHeight <= tabsEl.clientHeight) {
      return 0
    }
    // Never more than a quarter row, so most of the edge row stays a target.
    let band = Math.min(DRAG_SCROLL_BAND, rowPitch(tabsEl) / 4)
    if (y < rect.top + band) {
      return -1
    }
    if (y > rect.bottom - band) {
      return 1
    }
    return 0
  }

  function onOver(event) {
    let d = bandDirection(event)
    if (d == dir) {
      return
    }
    stop()
    if (d) {
      dir = d
      since = Date.now()
      timer = win.setInterval(tick, DRAG_SCROLL_STEP)
    }
  }

  return { onOver, end }
}

function patch(win) {
  try {
    var tabsProto = win.customElements.get('tabbrowser-tabs').prototype
  } catch(e) {
    console.warn('Paxmod: tab box not found in this win')
    return
  }
  if (tabsProto._handleTabSelect_orig) {
    console.warn('Paxmod: tab box already patched in this win')
    return
  }
  function patchMethod(proto, name, f) {
    proto[name + '_orig'] = proto[name]
    proto[name] = f
  }

  // Keep the selected tab visible inside the wrapped, vertically scrolled tab
  // list. The native version only scrolls when the arrowscrollbox reports
  // (horizontal) overflow, which never happens in the multi-row layout.
  patchMethod(tabsProto, '_handleTabSelect', function(aInstant) {
    this._handleTabSelect_orig(aInstant)
    let item = this.selectedItem
    if (item && item.scrollIntoView) {
      item.scrollIntoView({ block: 'nearest', behavior: 'instant' })
    }
    snapRowScroll(this)
  })

  // Drag and drop: do NOT replace the drop handling itself. The native
  // handle_drop computes the index from the element under the cursor (row
  // agnostic), moves/adopts tabs (also from other windows), and knows about
  // pinned tabs and tab groups. We only fix the geometry:
  let dndProto = dragAndDropProto(win)
  if (dndProto) {
    if (!dndProto._getDropIndex_orig) {
      patchMethod(dndProto, '_getDropIndex', function(event) {
        try {
          return rowAwareDropIndex(this, event)
        } catch (e) {
          console.warn('Paxmod: rowAwareDropIndex failed: ' + e)
          return this._getDropIndex_orig(event)
        }
      })
      // The native move animation translates tabs along the X axis only,
      // which turns into a mess when the tabs wrap. Instead of transforming
      // tabs, just show the native drop indicator at the 2D insertion point.
      // IMPORTANT: the native same-window drop path doesn't recompute the
      // index; it reads dropElement/dropBefore from the drag's state object
      // (see dragDataOf), which the native _animateTabMove maintains -- so we
      // must maintain them too.
      patchMethod(dndProto, '_animateTabMove', function(event) {
        let items = this._tabbrowserTabs.dragAndDropElements
        let ind = this._tabDropIndicator
        if (!items.length) {
          return
        }
        let dropIndex = this._getDropIndex(event)

        let draggedTab = event.dataTransfer.mozGetDataAt(
          'application/x-moz-tabbrowser-tab', 0)
        let dragData = draggedTab && dragDataOf(this, draggedTab)
        if (dragData) {
          // Find the insertion element, skipping the elements being dragged.
          let movingSet = new Set(dragData.movingTabs || [draggedTab])
          let el = null
          let before = true
          for (let k = dropIndex; k < items.length; k++) {
            if (!movingSet.has(items[k])) {
              el = items[k]
              before = true
              break
            }
          }
          if (!el) {
            for (let k = Math.min(dropIndex, items.length) - 1; k >= 0; k--) {
              if (!movingSet.has(items[k])) {
                el = items[k]
                before = false
                break
              }
            }
          }
          dragData.dropElement = el || undefined
          dragData.dropBefore = el ? before : undefined
        }

        if (ind) {
          // #tabbrowser-arrowscrollbox is display:contents here and reports an
          // all-zero rect; the strip itself is the indicator's containing block.
          let box = this._tabbrowserTabs.getBoundingClientRect()
          let x, y
          if (dropIndex >= items.length || !items[dropIndex]) {
            let rect = items[items.length - 1].getBoundingClientRect()
            x = rect.right - box.left
            y = rect.top - box.top
          } else {
            let rect = items[dropIndex].getBoundingClientRect()
            x = rect.left - box.left
            y = rect.top - box.top
          }
          ind.hidden = false
          ind.style.transform =
            'translate(' + Math.round(x) + 'px, ' + Math.round(y) + 'px)'
        }
      })
      // Runs at the end of every drop/dragend: un-park any residual scroll.
      patchMethod(dndProto, '_resetTabsAfterDrop', function(...args) {
        let result = this._resetTabsAfterDrop_orig(...args)
        snapRowScroll(this._tabbrowserTabs)
        return result
      })
    }
  } else {
    console.warn('Paxmod: TabDragAndDrop not found; drag patches skipped')
  }

  let tabsEl = win.document.getElementById('tabbrowser-tabs')
  let arrowscrollbox = win.document.querySelector('#tabbrowser-arrowscrollbox')

  // Native drag autoscroll only runs through the arrowscrollbox's scroll
  // buttons, and only while it reports itself overflowing -- neither is ever
  // true in the wrapped layout. Without this you cannot drag a tab into a row
  // that maxTabRows has scrolled out of view. See dragAutoScroll.
  if (tabsEl) {
    let scroller = dragAutoScroll(win, tabsEl)
    tabsEl._paxmodDragScroll = scroller
    // On the window, not the strip: motion anywhere outside the scroll band
    // must stop a scroll that is running off its timer.
    win.addEventListener('dragover', scroller.onOver, true)
    win.addEventListener('drop', scroller.end, true)
    win.addEventListener('dragend', scroller.end, true)
  }

  // Make sure the arrowscrollbox doesn't swallow mouse wheel events, so they
  // get propagated to the tab list, allowing the user to scroll up and down.
  // (The native listener is registered as ('wheel', tabsElement, capture).)
  if (arrowscrollbox && tabsEl) {
    arrowscrollbox.removeEventListener('wheel', tabsEl, true)
  } else {
    console.warn('Paxmod: arrowscrollbox not found')
  }

  // fix arrowscrollbox > scrollbox part > slot so that it has a part name
  for (let slot of itemsWrapperSlots(win)) {
    // Remember what was there (usually nothing) so unpatch() can put the
    // chrome's shadow DOM back exactly as it found it.
    if (!('_paxmodPartOrig' in slot)) {
      slot._paxmodPartOrig = slot.getAttribute('part')
    }
    slot.setAttribute('part', 'items-wrapper')
  }
}

// Shadow-DOM slots that browser.css needs to address by ::part(). Both tab
// containers need it here: #tabbrowser-arrowscrollbox (unpinned) and
// #pinned-tabs-container (pinned), so browser.css can dissolve both and let
// pinned + unpinned tabs share one wrapping flow.
var PART_HOSTS = ['#tabbrowser-arrowscrollbox', '#pinned-tabs-container']

function itemsWrapperSlots(win) {
  let slots = []
  for (let sel of PART_HOSTS) {
    let box = win.document.querySelector(sel)
    if (!box || !box.shadowRoot) {
      console.warn('Paxmod: no shadowRoot for ' + sel)
      continue
    }
    let slot = box.shadowRoot.querySelector('scrollbox > slot')
    if (slot) {
      slots.push(slot)
    } else {
      console.warn('Paxmod: scrollbox flexbox not found in ' + sel)
    }
  }
  return slots
}

function unpatch(win) {
  var ce = win.customElements && win.customElements.get('tabbrowser-tabs')
  if (!ce) {
    return
  }
  var tabsProto = ce.prototype
  if (!tabsProto._handleTabSelect_orig) {
    console.warn('Paxmod: tab box not patched')
    return
  }
  function unpatchMethod(proto, name) {
    proto[name] = proto[name + '_orig']
    delete proto[name + '_orig']
  }
  unpatchMethod(tabsProto, '_handleTabSelect')
  let dndProto = dragAndDropProto(win)
  if (dndProto && dndProto._getDropIndex_orig) {
    unpatchMethod(dndProto, '_getDropIndex')
    unpatchMethod(dndProto, '_animateTabMove')
    unpatchMethod(dndProto, '_resetTabsAfterDrop')
  }
  let tabsEl = win.document.getElementById('tabbrowser-tabs')
  let arrowscrollbox = win.document.querySelector('#tabbrowser-arrowscrollbox')
  if (tabsEl && tabsEl._paxmodDragScroll) {
    let scroller = tabsEl._paxmodDragScroll
    scroller.end()
    win.removeEventListener('dragover', scroller.onOver, true)
    win.removeEventListener('drop', scroller.end, true)
    win.removeEventListener('dragend', scroller.end, true)
    delete tabsEl._paxmodDragScroll
  }
  if (arrowscrollbox && tabsEl) {
    arrowscrollbox.addEventListener('wheel', tabsEl, true)
  } else {
    console.warn('Paxmod: arrowscrollbox not found')
  }

  // Leave no trace in the chrome's shadow DOM: an extension that has been
  // disabled or uninstalled must not keep a ::part() hook alive until the
  // next restart.
  for (let slot of itemsWrapperSlots(win)) {
    if ('_paxmodPartOrig' in slot) {
      if (slot._paxmodPartOrig === null) {
        slot.removeAttribute('part')
      } else {
        slot.setAttribute('part', slot._paxmodPartOrig)
      }
      delete slot._paxmodPartOrig
    }
  }
}

this.paxmod = class extends ExtensionAPI {
  onShutdown(reason) {
    unload()
  }

  getAPI(context) {
    return {
      paxmod: {
        async load() {
          load()
        }
      }
    }
  }
}
