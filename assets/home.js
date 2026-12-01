// Home page: patch the player's own Pokémon Platinum (US) dump in the browser, or update an earlier beta build's
// game file to this one. patches/updates.json lists the earlier builds: {SHA1: {version, patch, keepsSave}}, written
// by tools/complete/update_beta_site.py with each release. The new file keeps the same name as every build's, so the
// player's save file, named after the game, goes on working with it.
(() => {
  const RELEASE = {
    name: 'Pokemon Sovereign Platinum Beta.nds',
    version: 'V0.1.0.0',
    sha1: 'b061f8cb1e34680b8b1f9b3445780255e68f3e65',
  };
  const DUMPS = {
    '0862ec35b24de5c7e2dcb88c9eea0873110d755c': { label: 'Platinum (US) Rev 1', patch: 'patches/SovereignPlatinum-Beta-Rev1.xdelta' },
    'ce81046eda7d232513069519cb2085349896dec7': { label: 'Platinum (US) Rev 0', patch: 'patches/SovereignPlatinum-Beta-Rev0.xdelta' },
  };

  const drop = document.getElementById('rom-drop');
  const input = document.getElementById('rom-file');
  const status = document.getElementById('patch-status');
  const text = document.getElementById('patch-text');
  const bar = document.getElementById('patch-bar');
  if (!drop || !input) return;

  const show = (kind, message, progress) => {
    status.className = 'status is-shown ' + kind;
    text.textContent = message;
    bar.parentElement.hidden = progress === undefined;
    if (progress !== undefined) bar.style.width = Math.round(progress * 100) + '%';
  };

  async function fetchPatch(url, onProgress) {
    const res = await fetch(url);
    if (!res.ok) throw new Error('the patch could not be downloaded (' + res.status + ')');
    const total = Number(res.headers.get('content-length')) || 0;
    if (!res.body || !total) return new Uint8Array(await res.arrayBuffer());
    const out = new Uint8Array(total);
    const reader = res.body.getReader();
    let at = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      out.set(value, at);
      at += value.length;
      onProgress(at / total);
    }
    return at === total ? out : out.subarray(0, at);
  }

  function save(bytes, name) {
    const url = URL.createObjectURL(new Blob([bytes], { type: 'application/octet-stream' }));
    const a = document.createElement('a');
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  }

  async function updates() {
    try {
      const res = await fetch('patches/updates.json', { cache: 'no-cache' });
      return res.ok ? await res.json() : {};
    } catch (e) {
      return {};
    }
  }

  let busy = false;
  async function run(file) {
    if (busy || !file) return;
    busy = true;
    drop.setAttribute('aria-disabled', 'true');
    try {
      show('info', 'Reading your file…');
      const rom = new Uint8Array(await file.arrayBuffer());
      show('info', 'Checking which version of Platinum this is…');
      const digest = await VCDiff.sha1(rom);
      if (digest === RELEASE.sha1) {
        show('ok', 'This file is already Sovereign Platinum (this beta build). There is nothing to patch.');
        return;
      }
      const dump = DUMPS[digest];
      const update = dump ? null : (await updates())[digest];
      if (update) {
        const what = 'Found your ' + update.version + ' game. Downloading the update to ' + RELEASE.version + '…';
        show('info', what, 0);
        const patch = await fetchPatch(update.patch, f => show('info', what, f));
        show('info', 'Applying the update…', 0);
        const out = await VCDiff.vcdiff(rom, patch, f => show('info', 'Applying the update…', f));
        show('info', 'Verifying the result…');
        if (await VCDiff.sha1(out) !== RELEASE.sha1) {
          show('err', 'The updated file didn’t verify. Try again, or patch a clean Platinum dump instead.');
          return;
        }
        save(out, RELEASE.name);
        show('ok', 'Done: ' + RELEASE.version + ' is saving as “' + RELEASE.name + '”. ' + (update.keepsSave
          ? 'Put it in place of your old game file, with the same name, and keep your save file beside it: your progress carries over.'
          : 'Saves from ' + update.version + ' don’t carry over to this build, so start a new save.'));
        return;
      }
      if (!dump) {
        show('err', 'This isn’t a clean Pokémon Platinum (US) dump or an earlier beta build the page knows (SHA-1 ' + digest + '). Use an untrimmed, unpatched dump of the US cartridge.');
        return;
      }
      show('info', 'Found ' + dump.label + '. Downloading the patch…', 0);
      const patch = await fetchPatch(dump.patch, f => show('info', 'Found ' + dump.label + '. Downloading the patch…', f));
      show('info', 'Applying the patch…', 0);
      const out = await VCDiff.vcdiff(rom, patch, f => show('info', 'Applying the patch…', f));
      show('info', 'Verifying the result…');
      if (await VCDiff.sha1(out) !== RELEASE.sha1) {
        show('err', 'The patched file didn’t verify. Try again, or download the patch below and apply it with ROM Patcher JS.');
        return;
      }
      save(out, RELEASE.name);
      show('ok', 'Done. Your browser is saving “' + RELEASE.name + '” (256 MB). Start a new save file to play.');
    } catch (e) {
      show('err', 'Something went wrong: ' + (e && e.message ? e.message : e) + '.');
    } finally {
      busy = false;
      drop.removeAttribute('aria-disabled');
      input.value = '';
    }
  }

  input.addEventListener('change', () => run(input.files[0]));
  ['dragenter', 'dragover'].forEach(t => drop.addEventListener(t, e => { e.preventDefault(); drop.classList.add('is-over'); }));
  ['dragleave', 'drop'].forEach(t => drop.addEventListener(t, e => { e.preventDefault(); drop.classList.remove('is-over'); }));
  drop.addEventListener('drop', e => run(e.dataTransfer.files[0]));
})();
