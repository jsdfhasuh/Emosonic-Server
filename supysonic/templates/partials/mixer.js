  const pair = device => JSON.stringify([document.body.dataset.account, device?.clientId, device?.deviceSessionId]);
  const cards = new Map();
  const closedGroups = new Set();
  const element = id => document.getElementById(id);

  function authorized() {
    const context = state.context;
    return state.client?.state === 'ready' && selectedDevice() && context && !state.pendingContextId
      && context.authorityClientId === state.selectedClientId
      && context.authorityDeviceSessionId === state.selectedSession
      && context.playbackContextId === state.selectedContextId
      && bindingFor(state.selectedClientId)?.playbackContextId === state.selectedContextId;
  }

  function confirmedSource() {
    return authorized() && state.deviceStates.find(d => pair(d) === pair(selectedDevice())
      && d.trackId && d.trackId === currentTrackId() && d.appliedControlVersion === state.context.controlVersion
      && (!d.contextEpoch || d.contextEpoch === state.context.epoch));
  }

  function canAdjust(target) {
    return state.client?.state === 'ready' && state.client.capability('remoteVolumeControl')
      && target?.capabilities.remoteVolumeControl && target.capabilities.canSetVolume;
  }

  function discardVolume(key) {
    const item = state.volumes.get(key);
    clearTimeout(item?.timer);
    clearTimeout(item?.expiry);
    state.volumes.delete(key);
  }

  async function flushDeviceVolume(key, item) {
    if (state.volumes.get(key) !== item || item.sending || item.pending == null) return;
    const target = playerDevices().find(d => pair(d) === key);
    if (!canAdjust(target)) return discardVolume(key);
    const volume = item.pending;
    item.pending = null;
    item.sending = true;
    try {
      await state.client.request('device.setVolume', {
        targetClientId: target.clientId, targetDeviceSessionId: target.deviceSessionId, volume,
      });
    } catch (error) {
      if (state.volumes.get(key) !== item) return;
      if (item.pending == null) item.preview = null;
      showError(displayName(target) + ' · ' + error.message);
    } finally {
      if (state.volumes.get(key) === item) {
        item.sending = false;
        if (item.pending != null) {
          clearTimeout(item.timer);
          item.timer = setTimeout(() => flushDeviceVolume(key, item), 100);
        } else {
          item.expiry = setTimeout(() => { discardVolume(key); updateCapabilityUi(); }, 4500);
        }
        updateCapabilityUi();
      }
    }
  }

  function scheduleDeviceVolume(value, immediate = false, target = selectedDevice()) {
    if (!canAdjust(target)) return;
    const key = pair(target);
    const item = state.volumes.get(key) || {};
    state.volumes.set(key,item);
    clearTimeout(item.timer);
    clearTimeout(item.expiry);
    item.pending = item.preview = Math.max(0, Math.min(100, Math.round(Number(value))));
    item.timer = setTimeout(() => flushDeviceVolume(key,item), immediate ? 0 : 150);
    updateCapabilityUi();
  }

  function eligibleMembers() {
    return playerDevices().filter(d => d.clientId !== state.selectedClientId && d.capabilities.supportsBroadcast
      && !state.summaries.get(pair(d))?.broadcastId);
  }

  function canStartGroup() {
    return confirmedSource()?.state === 'playing' && state.checked.size > 0 && state.checked.size <= 20
      && eligibleMembers().filter(d => state.checked.has(pair(d))).length === state.checked.size;
  }

  function groupSelection() {
    const recipients = eligibleMembers().filter(d => state.checked.has(pair(d))).map(distinctName).join('、');
    const source = distinctName(selectedDevice());
    return recipients ? i18n('Sync ' + source + ' to ' + recipients, '用' + source + '同步播放到' + recipients)
      : i18n('Choose a playing source, then select up to 20 other players.', '选择正在播放的设备作为源，再勾选 1–20 台其他播放器。');
  }

  function distinctName(device) {
    return device && window.emoMusic ? emoMusic.deviceLabel(device,playerDevices(),displayName) : displayName(device);
  }

  async function toggleCard(key) {
    const target = playerDevices().find(d => pair(d) === key);
    const summary = state.summaries.get(key);
    const contextId = target && bindingFor(target.clientId)?.playbackContextId;
    if (!contextId || contextId !== summary?.playbackContextId || summary.broadcastId || state.stale) return;
    const action = summary.state === 'playing' ? 'player.pause' : 'player.play';
    await selectPlayer(target.clientId,target.deviceSessionId);
    const generation = state.selectionGeneration;
    await refreshSelected();
    if (pair(selectedDevice()) !== key || generation !== state.selectionGeneration || state.selectedContextId !== contextId
        || confirmedSource()?.state !== summary.state || currentTrackId() !== summary.trackId
        || state.context.controlVersion !== summary.controlVersion || state.context.epoch !== summary.epoch) {
      throw new Error(i18n('The source changed. Check the device again.', '播放源已变化，请重新核对设备。'));
    }
    await sendControl(action);
    window.emoMusic.refresh();
  }

  function createCard(key,device) {
    const card = element('mixer-template').content.firstElementChild.cloneNode(true);
    card.dataset.clientId = device.clientId;
    card.dataset.session = device.deviceSessionId;
    const find = selector => card.querySelector(selector);
    const volume = find('input[type=range]');
    const check = find('input[type=checkbox]');
    const open = async precision => {
      await selectPlayer(device.clientId,device.deviceSessionId);
      if (precision && pair(selectedDevice()) === key) window.bootstrap.Tab.getOrCreateInstance(element('precision-tab')).show();
    };
    const fail = error => showError(error.message);
    volume.oninput = () => scheduleDeviceVolume(volume.value,false,device);
    volume.onchange = () => scheduleDeviceVolume(volume.value,true,device);
    check.onchange = () => {
      if (check.checked && state.checked.size < 20) state.checked.add(key);
      else state.checked.delete(key);
      updateCapabilityUi();
    };
    find('.choose-source').onclick = () => open(false).catch(fail);
    find('.open-player').onclick = () => open(true).catch(fail);
    find('.toggle-player').onclick = () => runControlOperation(() => toggleCard(key)).catch(fail);
    element('mixer-devices').append(card);
    return {card,find,volume,check};
  }

  function renderMixer() {
    const devices = playerDevices();
    const live = new Set(devices.map(pair));
    for (const [key,row] of cards) {
      if (!live.has(key)) {
        row.card.remove();
        cards.delete(key);
        discardVolume(key);
      }
    }
    const eligible = new Set(eligibleMembers().map(pair));
    for (const key of state.checked) if (!eligible.has(key)) state.checked.delete(key);
    element('mixer-empty').hidden = !!devices.length;
    const selected = pair(selectedDevice());
    const group = state.activeBroadcast;
    element('existing-groups').hidden = !!group || !element('existing-groups').childElementCount;
    for (const device of devices) {
      const key = pair(device);
      if (!cards.has(key)) cards.set(key,createCard(key,device));
      const {card,find,volume,check} = cards.get(key);
      const summary = state.summaries.get(key);
      const name = displayName(device);
      const current = selected === key;
      card.classList.toggle('selected',current);
      find('h3').textContent = name;
      find('.identity').textContent = device.clientId.slice(-8);
      find('.identity').title = device.clientId;
      const member = group && state.participantStates.find(p => pair(p) === key);
      const issue = group?.participants?.includes(device.clientId) && memberStatus(member, group);
      const status = issue ? null : member?.state || current && confirmedSource()?.state || summary?.state;
      find('.state-flag').textContent = state.stale ? i18n('Stale','已过期')
        : issue || window.emoMusic?.stateName(status) || '–';
      find('.state-flag').classList.toggle('playing',status === 'playing');
      const meta = current && confirmedSource() && currentTrackMeta() || summary;
      const artwork = find('.device-art');
      if (window.emoMusic && artwork.dataset.src !== (meta?.coverUrl || '-')) {
        artwork.dataset.src = meta?.coverUrl || '-';
        artwork.replaceChildren(window.emoMusic.art(meta));
      }
      find('.singer').textContent = meta?.artist || '';
      find('.song').textContent = meta?.title
        || (summary?.ambiguous ? i18n('Multiple contexts','多个活动队列') : '—');
      const toggle = find('.toggle-player');
      toggle.setAttribute('aria-label', (status === 'playing' ? i18n('Pause','暂停') : i18n('Play','播放')) + ' · ' + distinctName(device));
      toggle.classList.toggle('playing',status === 'playing');
      find('.open-player').textContent = i18n('Details','精控');
      find('label span').textContent = i18n('Include in group','加入群播');
      find('.independent-volume small span').textContent = i18n('Individual volume','独立音量');
      toggle.disabled = state.stale || !summary?.trackId || !!summary.broadcastId || !!state.activeBroadcast
        || !device.capabilities[status === 'playing' ? 'canPause':'canPlay'] || state.controlBusy
        || summary.playbackContextId !== bindingFor(device.clientId)?.playbackContextId || state.client.state !== 'ready';
      const source = find('.choose-source');
      source.textContent = current ? i18n('Source','播放源') : i18n('Select source','选为源');
      source.disabled = current || !!group || state.broadcastBusy;
      source.classList.toggle('btn-primary',current);
      find('.open-player').disabled = !!group && !current;
      find('label').hidden = !selectedDevice() || current || !!group;
      check.disabled = !eligible.has(key) || state.broadcastBusy || !state.client.capability('supportsBroadcast')
        || !state.checked.has(key) && state.checked.size >= 20;
      check.checked = state.checked.has(key);
      volume.disabled = !canAdjust(device);
      if (volume.disabled) discardVolume(key);
      const preview = state.volumes.get(key)?.preview;
      const actual = device.volumeState?.volume ?? summary?.volume;
      const value = preview ?? actual;
      volume.setAttribute('aria-label',name + i18n(' volume',' 音量'));
      if (value != null) volume.value = value;
      find('output').textContent = value == null ? i18n('Awaiting report','待回报') : value + '%' + (preview != null ? ' …' : '');
      find('.vol-reason').textContent = volume.disabled ? i18n('Remote volume unavailable','不支持远程调音') : '';
    }
    const description = group ? element('strict-broadcast-summary').textContent : groupSelection();
    text('broadcast-choices',description);
    text('mixer-summary',description);
    element('mixer-start').hidden = !!group;
    element('mixer-start').disabled = element('strict-broadcast-start').disabled;
    element('mixer-manage').hidden = !group;
  }

  function replacementTarget() {
    const proof = window.emoMusic?.orderedTarget();
    if (!authorized() || !proof || pair(proof) !== pair(selectedDevice()) || proof.contextId !== state.selectedContextId
        || !selectedDevice().capabilities.canPlay || state.activeBroadcast || !state.context.queueSongIds?.length
        || state.summaries.get(pair(proof))?.broadcastId || state.stale) return null;
    return JSON.stringify([pair(proof), proof.contextId, state.context.epoch, state.context.controlVersion, state.context.queueRevision]);
  }

  function updateReplacement() {
    if (!state.candidate) return;
    const ready = replacementTarget();
    const name = distinctName(selectedDevice()), count = state.candidate.length;
    element('remote-replace').disabled = !ready || !!state.replacement || state.controlBusy || state.resolving;
    text('remote-replace',i18n('Replace ' + name + ' queue and play ' + count + ' tracks','替换' + name + '队列并播放 ' + count + ' 首'));
    if (!state.replacement && !state.result) text('remote-result',ready ? '' :
      i18n('Select a compatible source. Ordered replacement has not been verified.', '请选择播放源。尚未确认目标支持整单有序替换。'));
  }

  function endReplacement(done, reason) {
    clearTimeout(state.replacement?.timer);
    clearTimeout(state.replacement?.check);
    state.replacement = null;
    state.result = reason || (done ? i18n('Playback confirmed','已确认播放') : i18n('Outcome unknown. Check the device.','结果待核对，请检查目标设备。'));
    text('remote-result',state.result);
    updateReplacement();
  }

  function checkReplacement(report) {
    const request = state.replacement;
    if (!request) return;
    const c = state.context;
    if (!authorized() || pair(selectedDevice()) !== request.key || c.playbackContextId !== request.cid || c.epoch !== request.epoch
        || c.controlVersion > request.version || c.queueRevision > request.revision) return endReplacement(false);
    if (report && pair(report) === request.key && report.origin === 'remoteCommand'
        && report.commandControlVersion === request.version) {
      if (report.executionStatus === 'failed') return endReplacement(false,
        i18n('Playback failed','播放失败') + ' · ' + (report.errorCode || '—'));
      if (report.executionStatus === 'committed' && report.appliedControlVersion === request.version
          && report.trackId === request.ids[0] && report.state === 'playing') request.executed = true;
    }
    if (!request.ack || !request.executed) return;
    if (c.controlVersion === request.version && c.queueRevision === request.revision
        && c.currentIndex === 0 && c.trackId === request.ids[0] && JSON.stringify(c.queueSongIds) === JSON.stringify(request.ids)) {
      return endReplacement(true);
    }
    // A committed event may precede the authoritative queue projection.
    // Read status once, never replay the original command.
    if (!request.check) request.check = setTimeout(() => {
      if (state.replacement === request && authorized() && pair(selectedDevice()) === request.key) {
        refreshSelected().catch(error => showError(error.message));
      }
    }, 250);
  }

  async function replaceQueue() {
    const expected = replacementTarget();
    if (!expected || state.replacement || state.resolving || !window.confirm(element('remote-replace').textContent + '?')) return;
    state.resolving = true;
    updateReplacement();
    try {
      const ids = state.candidate.map(t => t.id);
      api.validateQueue(ids,0);
      const tracks = await window.emoMusic.resolve(state.intent);
      await refreshBindings();
      await refreshSelected();
      if (expected !== replacementTarget() || JSON.stringify(ids) !== JSON.stringify(tracks.map(t => t.id))) {
        return endReplacement(false,i18n('Source or list changed. Nothing sent.','设备或列表已变化，未提交。'));
      }
      const c = state.context;
      const req = state.replacement = {key:pair(selectedDevice()),cid:c.playbackContextId,ids,epoch:c.epoch,
        version:c.controlVersion+1,revision:c.queueRevision+1};
      req.timer = setTimeout(() => endReplacement(false),15000);
      text('remote-result',i18n('Sending…','正在提交…'));
      const ack = await state.client.request('queue.playItem',{playbackContextId:req.cid,queueSongIds:ids,
        queueIndex:0,baseQueueRevision:c.queueRevision,baseControlVersion:c.controlVersion});
      if (state.replacement !== req) return;
      req.ack = true;
      if (Number.isInteger(ack.payload?.queueRevision)) req.revision = ack.payload.queueRevision;
      text('remote-result',i18n('Accepted. Waiting for player.','已受理，等待播放器执行。'));
      checkReplacement(confirmedSource());
    } catch (error) {
      endReplacement(false,error.code && !/timeout|disconnect|offline/.test(error.code) ? error.message : undefined);
    } finally {
      state.resolving = false;
      updateReplacement();
    }
  }

  window.addEventListener('emosonic:probe',updateReplacement);
  window.addEventListener('emosonic:account-changed',() => {
    state.client?.disconnect();
    state.volumes.forEach((_,key) => discardVolume(key));
    element('strict-control-root').inert = true;
  });
  window.addEventListener('emosonic:language-change',() => {
    setPlaybackState(element('strict-selected-state').dataset.state);
    renderBroadcast();
  });
  window.addEventListener('emosonic:devices',event => {
    state.stale = event.detail.stale;
    state.summaries = new Map(event.detail.devices.map(d => [pair(d),d]));
    const known = playerDevices();
    if (!state.stale && state.client?.state === 'ready' && !state.refreshingDevices
        && (known.length !== state.summaries.size || known.some(d => !state.summaries.has(pair(d))))) {
      // device.list is a point-in-time capability snapshot. A later registration
      // can be visible in the summary before the controller knows its session.
      state.refreshingDevices = true;
      state.client.request('device.list',{}).catch(error => showError(error.message))
        .finally(() => { state.refreshingDevices = false; });
    }
    const existing = element('existing-groups');
    const groups = (event.detail.groups || []).filter(g => !closedGroups.has(g.broadcastId));
    const original = groups.find(g => g.broadcastId === state.activeBroadcast?.broadcastId
      && g.playbackContextId === state.activeBroadcast.playbackContextId);
    if (!state.stale && original && !authorized() && state.client?.state === 'ready'
        && !state.pendingContextId && state.devices.some(d => pair(d) === pair(original))) {
      // The source may finish its binding after device.list, with no further
      // presence event. Resolve only this group's original device session.
      state.selectedClientId = original.clientId;
      state.selectedSession = original.deviceSessionId;
      refreshBindings().then(refreshSelected).catch(error => showError(error.message));
    }
    const signature = JSON.stringify([state.stale,groups]);
    if (existing.dataset.groups !== signature) {
      existing.dataset.groups = signature;
      existing.replaceChildren();
      for (const group of groups) {
        const button = document.createElement('button');
        button.className = 'btn';
        button.disabled = state.stale;
        button.textContent = (group.lifecycleState === 'waitingForSource'
          ? i18n('Waiting for original source','等待原播放设备恢复') : i18n('Active group','进行中的群播'))
          + ' · ' + group.clientId.slice(-8);
        button.onclick = async () => {
          if (state.activeBroadcast || state.broadcastBusy || closedGroups.has(group.broadcastId)
              || !state.client?.capability('supportsBroadcast') || state.client.state !== 'ready') return;
          try {
            await unsubscribeSelected();
            state.selectedClientId = group.clientId;
            state.selectedSession = group.deviceSessionId;
            state.activeBroadcast = group;
            renderBroadcast();
            await refreshBindings();
            await refreshBroadcast();
          } catch (error) { showError(error.message); }
        };
        existing.append(button);
      }
    }
    const row = state.summaries.get(pair(selectedDevice()));
    if (!state.stale && row?.broadcastId && row.playbackContextId === state.selectedContextId
        && !closedGroups.has(row.broadcastId) && !state.activeBroadcast) {
      state.activeBroadcast = {broadcastId:row.broadcastId,playbackContextId:row.playbackContextId,lifecycleState:row.groupState};
    }
    if (state.activeBroadcast && state.client?.state === 'ready') refreshBroadcast().catch(error => showError(error.message));
    updateCapabilityUi();
  });

  document.addEventListener('DOMContentLoaded',async () => {
    const query = new URLSearchParams(location.search);
    const kind = ['playSmartCard','playPlaylist','playTrack','playMood','playAlbum'].find(k => query.has(k));
    if (!kind) return;
    element('remote-candidate').hidden = false;
    state.intent = {kind,key:query.get(kind),revision:query.get('revision')};
    try {
      state.candidate = await window.emoMusic.resolve(state.intent);
      text('remote-title',state.candidate[0].title);
      element('remote-replace').onclick = replaceQueue;
      updateReplacement();
    } catch (error) { text('remote-result',error.message); }
  });
