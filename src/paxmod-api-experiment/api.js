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

function load() {
  for (let win of wm.getEnumerator('navigator:browser')) {
    patch(win)
  }
  wm.addListener(listener)
}

function unload() {
  for (let win of wm.getEnumerator('navigator:browser')) {
    unpatch(win)
  }
  wm.removeListener(listener)
}

// Multi-row replacement for TabDragAndDrop._getDropIndex: pick the insertion
// point by row (screenY) first, then by horizontal middle within the row.
// Indexes are elementIndex values (they span the pinned container, tab group
// labels and the regular tabs), so the native handle_drop/moveTabTo/adoptTab
// consumers keep working. (LTR only, like the rest of Paxmod's row math.)
function rowAwareDropIndex(dnd, event) {
  let items = dnd._tabbrowserTabs.dragAndDropElements
  if (!items.length) {
    return 0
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

// The wrapped tab list always carries a few px of phantom scrollable slack
// (slot.scrollHeight > clientHeight even when every row fits), and drag or
// scrollIntoView operations can park the list scrolled by that slack, leaving
// all rows vertically shifted. Snap the scroll position to whole rows.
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

function snapRowScroll(tabsEl) {
  try {
    let slot = tabsEl.arrowScrollbox.shadowRoot.querySelector('scrollbox > slot')
    if (!slot || slot.scrollTop === 0) {
      return
    }
    let rowH = rowPitch(tabsEl.arrowScrollbox)
    if (rowH > 0) {
      slot.scrollTop = Math.round(slot.scrollTop / rowH) * rowH
    }
  } catch (e) {
    console.warn('Paxmod: snapRowScroll failed: ' + e)
  }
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
  let dndProto = win.TabDragAndDrop && win.TabDragAndDrop.prototype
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
      // index; it reads draggedTab._dragData.dropElement/dropBefore, which
      // the native _animateTabMove maintains -- so we must maintain them too.
      patchMethod(dndProto, '_animateTabMove', function(event) {
        let items = this._tabbrowserTabs.dragAndDropElements
        let ind = this._tabDropIndicator
        if (!items.length) {
          return
        }
        let dropIndex = this._getDropIndex(event)

        let draggedTab = event.dataTransfer.mozGetDataAt(
          'application/x-moz-tabbrowser-tab', 0)
        let dragData = draggedTab && draggedTab._dragData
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
          let box = this._tabbrowserTabs.arrowScrollbox.getBoundingClientRect()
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

// Shadow-DOM slots that browser.css needs to address by ::part().
var PART_HOSTS = ['#tabbrowser-arrowscrollbox']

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
  var tabsProto = win.customElements.get('tabbrowser-tabs').prototype
  if (!tabsProto._handleTabSelect_orig) {
    console.warn('Paxmod: tab box not patched')
    return
  }
  function unpatchMethod(proto, name) {
    proto[name] = proto[name + '_orig']
    delete proto[name + '_orig']
  }
  unpatchMethod(tabsProto, '_handleTabSelect')
  let dndProto = win.TabDragAndDrop && win.TabDragAndDrop.prototype
  if (dndProto && dndProto._getDropIndex_orig) {
    unpatchMethod(dndProto, '_getDropIndex')
    unpatchMethod(dndProto, '_animateTabMove')
    unpatchMethod(dndProto, '_resetTabsAfterDrop')
  }
  let tabsEl = win.document.getElementById('tabbrowser-tabs')
  let arrowscrollbox = win.document.querySelector('#tabbrowser-arrowscrollbox')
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
