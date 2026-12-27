(() => {
  const forms = '#review-album-form,#review-tracks-form,[data-review-artist-form]';
  const saved = new WeakMap();
  const pending = new WeakSet();
  const controls = form => Array.from(form.querySelectorAll('input:not([type=hidden]):not([readonly]),select,textarea'));
  const snapshot = form => JSON.stringify(controls(form).map(field =>
    field.type === 'file' ? Array.from(field.files,f => [f.name,f.size,f.lastModified]) :
    ['checkbox','radio'].includes(field.type) ? field.checked : field.value));
  const dirty = form => pending.has(form) || snapshot(form) !== saved.get(form);
  const changed = () => Array.from(document.querySelectorAll(forms)).some(dirty);
  const scan = () => document.querySelectorAll(forms).forEach(form => {
    if (!saved.has(form)) saved.set(form,snapshot(form));
  });
  const warn = () => window.alert(i18nText('Save your edits first.','请先保存已修改的内容。'));
  scan();
  window.reviewEdits = {
    scan,
    async save(form,options) {
      if (pending.has(form)) throw new Error(i18nText('Saving…','正在保存…'));
      pending.add(form);
      const disabled = controls(form).filter(field => !field.disabled);
      disabled.forEach(field => field.disabled = true);
      try {
        const response = await webFetch(form.action,options);
        const payload = await response.json();
        if (!response.ok || payload.status !== 'success') throw new Error(payload.message || i18nText('Save failed','保存失败'));
        saved.set(form,snapshot(form));
        return payload;
      } finally {
        disabled.forEach(field => field.disabled = false);
        pending.delete(form);
      }
    }
  };
  document.addEventListener('submit',event => {
    if (event.target.matches(forms)) {
      if (event.target.id !== 'review-album-form' || !Array.from(document.querySelectorAll('[data-review-artist-form]')).some(dirty)) return;
    } else if (!event.target.action.includes('/metadata/review-tasks/') || !changed()) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    warn();
  },true);
  document.addEventListener('click',event => {
    if (!event.target.closest('[data-review-task-action],[data-review-artist-remove]') || !changed()) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    warn();
  },true);
  window.addEventListener('beforeunload',event => {
    if (changed()) {
      event.preventDefault();
      event.returnValue = true;
    }
  });
})();
