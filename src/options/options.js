/* global browser */
import { getOptions, setOptions, defaultOptions } from '../background.js'

// Ask the background page to re-apply. Calling applyOptions() here would run in
// the options document's own module instance, which does not know which option
// sheet the background currently has registered.
const applyOptions = () => browser.runtime.sendMessage({type: 'paxmod:applyOptions'});

async function showOptions() {
  let options = await getOptions();
  for (let key in options) {
    let element = document.getElementById(key);
    if (!element) {
      continue;
    }
    if (element.type === 'checkbox') {
      element.checked = options[key];
    } else {
      element.value = options[key];
    }
  }
}

function saveOptions() {
  let newOptions = {};
  for (let key in defaultOptions) {
    let element = document.getElementById(key);
    let value = element.type === 'checkbox' ? element.checked : element.value;
    newOptions[key] = value;
  }
  setOptions(newOptions)
    .then(applyOptions);
}

function resetOptions() {
  setOptions(defaultOptions)
    .then(applyOptions)
    .then(showOptions);
}

// Imported settings become chrome-level CSS (userCSS is @imported, userCSSCode
// is inlined), so a shared settings file is effectively code. Accept only known
// keys, and only values of the type the default has.
function sanitizeOptions(raw) {
  let clean = {};
  let rejected = [];
  if (raw === null || typeof raw !== 'object' || Array.isArray(raw)) {
    return [clean, ['file does not contain a settings object']];
  }
  for (let key of Object.keys(raw)) {
    if (!(key in defaultOptions)) {
      rejected.push(`${key} (unknown setting)`);
      continue;
    }
    let want = typeof defaultOptions[key];
    let got = raw[key];
    if (want === 'number') {
      let n = Number(got);
      if (!Number.isFinite(n)) {
        rejected.push(`${key} (not a number)`);
        continue;
      }
      clean[key] = n;
    } else if (want === 'boolean') {
      if (typeof got !== 'boolean') {
        rejected.push(`${key} (not true/false)`);
        continue;
      }
      clean[key] = got;
    } else {
      if (typeof got !== 'string') {
        rejected.push(`${key} (not text)`);
        continue;
      }
      clean[key] = got;
    }
  }
  return [clean, rejected];
}

function importOptions(e) {
  let reader = new FileReader();
  let newOptions = {};
  reader.onload = (e => {
    try {
      newOptions = JSON.parse(e.target.result);
    } catch (error) {
      window.alert(error);
      return;
    }
    let [clean, rejected] = sanitizeOptions(newOptions);
    if (rejected.length) {
      window.alert('Ignored unknown or invalid settings:\n' + rejected.join('\n'));
    }
    setOptions(clean)
      .then(applyOptions)
      .then(showOptions);
  });
  reader.readAsText(e.target.files[0]);
}

async function exportOptions() {
  let options = await getOptions();
  let file = new Blob([JSON.stringify(options, null, 4)], {type: 'application/json'});
  let a = document.createElement('a');
  let url = URL.createObjectURL(file);
  let timestamp = new Date().toISOString().replaceAll(':','-');
  a.href = url;
  a.download = `paxmod-settings-${timestamp}.json`;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => {
    document.body.removeChild(a);
    window.URL.revokeObjectURL(url);
  }, 0);
}

document.addEventListener('DOMContentLoaded', showOptions);

document.querySelectorAll('.saveOptionsButton').forEach(x => x.addEventListener('click', saveOptions));
document.querySelectorAll('.resetOptionsButton').forEach(x => x.addEventListener('click', resetOptions));

document.querySelector('#importFile').addEventListener('change', importOptions);
document.querySelector('#exportButton').addEventListener('click', exportOptions);
