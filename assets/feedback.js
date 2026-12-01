// Feedback page: file names, size checks, the email's subject, and the save-file prompt before sending.
(() => {
  const form = document.getElementById('feedback');
  const dialog = document.getElementById('save-prompt');
  const save = document.getElementById('save');
  const MAX = 5 * 1024 * 1024;
  let confirmed = false;

  const describe = (input, label, hint) => {
    const out = document.getElementById(input.id + '-name');
    input.addEventListener('change', () => {
      const files = Array.from(input.files);
      const big = files.filter(f => f.size > MAX);
      if (big.length) {
        alert(big.map(f => f.name).join(', ') + (big.length > 1 ? ' are' : ' is') + ' over 5 MB. Please choose a smaller file, or share a link instead.');
        input.value = '';
      }
      const kept = Array.from(input.files);
      out.innerHTML = '';
      out.append(label);
      const small = document.createElement('small');
      small.textContent = kept.length ? kept.map(f => f.name).join(', ') : hint;
      out.append(small);
    });
  };
  describe(document.getElementById('shots'), 'Screenshots', 'PNG or JPEG, several allowed');
  describe(document.getElementById('video'), 'Video', 'MP4 or WebM');
  describe(save, 'Save file', '.sav or .dsv from your emulator or flashcart');

  const setSubject = () => {
    const cat = form.querySelector('input[name="Category"]:checked');
    const mode = form.querySelector('input[name="Game mode"]:checked');
    const type = document.getElementById('type').value;
    const sev = document.getElementById('severity').value;
    document.getElementById('subject').value =
      'Sovereign Platinum beta: ' + [cat && cat.value, mode && mode.value, type, sev].filter(Boolean).join(' · ');
  };

  form.addEventListener('submit', e => {
    setSubject();
    if (!confirmed && save.files.length === 0 && typeof dialog.showModal === 'function') {
      e.preventDefault();
      dialog.showModal();
    }
  });

  dialog.addEventListener('close', () => {
    if (dialog.returnValue === 'attach') {
      save.addEventListener('change', function sendAfterPick() {
        save.removeEventListener('change', sendAfterPick);
        if (save.files.length) {
          confirmed = true;
          form.requestSubmit();
        }
      });
      save.click();
    } else if (dialog.returnValue === 'skip') {
      confirmed = true;
      form.requestSubmit();
    }
  });
})();
