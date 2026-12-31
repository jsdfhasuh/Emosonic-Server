(() => {
  const id = name => document.getElementById(name);
  const audio = id('strict-player-audio'), stage = id('player-stage'), list = id('strict-player-queue');
  const t = window.i18nText;
  let cover, currentId, activeSearch, similar = [], queueKey, selectedPlaying;
  const colors = new Map();
  function updateCover(meta) {
    const url = meta?.coverUrl;
    if (cover === url) return;
    cover = url;
    const box = id('stage-cover');
    box.querySelector('img')?.remove();
    stage.style.removeProperty('--cover-color');
    if (!url) return;
    const image = new Image();
    image.alt = '';
    image.onload = () => {
      if (cover !== url || !window.FastAverageColor) return;
      if (!colors.has(url)) {
        try {
          const result = new FastAverageColor().getColor(image);
          if (result.error) return;
          colors.set(url,result.hex);
        } catch { return; }
      }
      stage.style.setProperty('--cover-color',colors.get(url));
    };
    image.onerror = () => image.remove();
    image.src = url + '?size=512';
    box.append(image);
  }
  function transport() {
    const play = id('strict-play'), pause = id('strict-pause');
    const active = document.activeElement;
    const playing = selectedPlaying ?? !audio.paused;
    play.hidden = playing; pause.hidden = !playing;
    stage.classList.toggle('paused',!playing);
    if (active === play || active === pause) (playing ? pause : play).focus({preventScroll:true});
  }
  for (const event of ['play','pause','ended','emptied']) audio.addEventListener(event,transport);
  audio.addEventListener('volumechange', () => window.emoPlayer?.render());
  function vinyl(enabled) {
    stage.classList.toggle('vinyl',enabled);
    id('exit-vinyl').hidden = !enabled;
    document.body.style.overflow = enabled ? 'hidden' : '';
    if (enabled) {
      stage.setAttribute('role','dialog');
      stage.setAttribute('aria-modal','true');
      for (let node=stage;node!==document.body;node=node.parentElement) {
        for (const sibling of node.parentElement.children) {
          if (sibling===node || sibling.inert || sibling.tagName==='SCRIPT') continue;
          sibling.inert = true;
          sibling.dataset.vinylInert = '';
        }
      }
    } else {
      stage.removeAttribute('role');
      stage.removeAttribute('aria-modal');
      for (const sibling of document.querySelectorAll('[data-vinyl-inert]')) {
        sibling.inert = false;
        delete sibling.dataset.vinylInert;
      }
    }
    (enabled ? id('exit-vinyl') : id('show-vinyl')).focus();
  }
  id('show-vinyl').onclick = () => vinyl(true);
  id('exit-vinyl').onclick = () => vinyl(false);
  window.addEventListener('keydown', e => {
    if (!stage.classList.contains('vinyl')) return;
    if (e.key === 'Escape') vinyl(false);
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase()==='k') {
      e.preventDefault();
      vinyl(false);
    }
  },true);
  async function loadSimilar() {
    activeSearch?.abort();
    const box = id('similar-results');
    similar = [];id('enqueue-similar').hidden = true;
    if (!currentId) {box.textContent = t('Choose a track first','请先选择曲目');return;}
    const current = activeSearch = new AbortController();
    box.textContent = t('Searching…','正在查找…');
    try {
      const data = await emoMusic.read(document.body.dataset.player+'/similar-tracks/'+encodeURIComponent(currentId),current.signal);
      if (current !== activeSearch || current.signal.aborted) return;
      similar = data.tracks;
      emoMusic.results(box,similar);
      if (!similar.length) box.textContent = t('No matches','没有相似曲目');
      id('enqueue-similar').hidden = !similar.length;
    } catch(error) { if (!current.signal.aborted) box.textContent = error.message; }
  }
  id('tab-similar').addEventListener('shown.bs.tab',loadSimilar);
  id('tab-similar').addEventListener('hide.bs.tab',() => activeSearch?.abort());
  id('enqueue-similar').onclick = () => window.emoPlayer.append(similar);
  id('tab-search').addEventListener('shown.bs.tab',() => id('strict-search').focus());
  function render(state, actions) {
    const trackId = state.queue[state.index], meta = state.trackMeta[trackId];
    selectedPlaying = state.playing;
    id('stage-mode').textContent = state.targetLabel || t('Solo','独立播放');
    id('strict-now-playing').textContent = meta?.title || trackId || t('Nothing playing','尚未选择曲目');
    id('strict-now-playing').title = id('strict-now-playing').textContent;
    id('stage-artist').textContent = [meta?.artist,meta?.album].filter(Boolean).join(' · ');
    id('stage-artist').title = id('stage-artist').textContent;
    id('queue-count').textContent = '(' + state.queue.length + ')';
    updateCover(meta);
    if (currentId !== trackId) {
      currentId = trackId;
      if (id('tab-similar').classList.contains('active')) loadSimilar();
    }
    const key = JSON.stringify([state.identity,state.itemIds,state.queue,state.queue.map(k => state.trackMeta[k]?.title),getLanguage(),actions.busy]);
    if (key !== queueKey) {
      queueKey = key;
      const top = list.scrollTop;
      list.replaceChildren();
      if (!state.queue.length) list.textContent = t('Your queue is empty. Search to add tracks.','队列为空，搜索加歌开始听。');
      state.queue.forEach((key,index) => {
        const track = state.trackMeta[key], row = document.createElement('li');
        row.className = 'song-row';
        const art = document.createElement('span');art.className = 'art';art.textContent = '♫';
        if (track?.coverUrl) {
          const img = new Image();img.loading='lazy';img.alt='';img.src=track.coverUrl+'?size=96';art.append(img);
        }
        const title = document.createElement('button'); title.className = 'song-copy';
        title.disabled = actions.busy;
        title.onclick = () => actions.play(index);
        const name = document.createElement('strong');name.textContent = track?.title || key;name.title=name.textContent;
        const artist = document.createElement('small');artist.textContent = track?.artist || '';
        title.append(name,artist);
        const time = document.createElement('small');time.className='console-muted';time.textContent=actions.format(track?.durationMs);
        row.append(art,title,time);
        for (const [op,symbol,label] of [['up','↑',t('Move up','上移')],['down','↓',t('Move down','下移')],['remove','×',t('Remove','移除')]]) {
          const button = document.createElement('button');
          button.className='btn';button.textContent=symbol;button.title=label;
          button.setAttribute('aria-label', label+' '+name.textContent);
          button.disabled=actions.busy || (op==='up' && index===0) || (op==='down' && index===state.queue.length-1);
          button.onclick=()=>actions.edit(index,op);
          row.append(button);
        }
        list.append(row);
      });
      list.scrollTop=top;
    }
    list.querySelector('.is-current')?.classList.remove('is-current');
    list.children[state.index]?.classList.add('is-current');
    transport();
  }
  window.renderPlayer = render;
  window.addEventListener('emosonic:language-change', () => {
    window.emoPlayer.render();
    if (similar.length) emoMusic.results(id('similar-results'),similar);
  });
  document.addEventListener('click', e => {
    const link = e.target.closest('a[href]');
    if (!audio.paused && link && link.origin === location.origin && !link.getAttribute('href').startsWith('#')) {
      link.target = '_blank'; link.rel = 'noopener';
    }
  }, true);
})();
