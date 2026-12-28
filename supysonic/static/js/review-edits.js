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
      const biography = form.matches('[data-review-artist-form]') && form.elements.biography;
      if (biography && biography.value === biography.defaultValue) {
        // The prefilled text belongs to the source, not necessarily the merge target.
        options.body.delete('biography');
      }
      pending.add(form);
      const disabled = controls(form).filter(field => !field.disabled);
      disabled.forEach(field => field.disabled = true);
      try {
        const response = await webFetch(form.action,options);
        const payload = await response.json();
        if (!response.ok || payload.status !== 'success') throw new Error(payload.message || i18nText('Save failed','保存失败'));
        if (biography) {
          if (payload.artist) biography.value = payload.artist.biography;
          biography.defaultValue = biography.value;
          if (form.elements.artist_photo.files.length || (payload.artist && !payload.artist.is_cover_art_fallback)) {
            form.querySelector('[data-review-artist-fallback]')?.remove();
          }
          form.elements.artist_photo.value = '';
          if (payload.artist?.edit_url) {
            form.action = payload.artist.edit_url;
            form.elements.primary_name.value = '';
          }
        }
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
