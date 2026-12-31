/* One active audio owner per browser, independent of the realtime connection. */
(() => {
  'use strict';
  const uuid = () => crypto.getRandomValues(new Uint32Array(4)).join('-');
  class PlayerOwnerLock {
    constructor(options) {
      this.options = options || {};
      this.name = this.options.name || 'emosonic-web-player-owner';
      this.storage = this.options.storage || (typeof localStorage !== 'undefined' ? localStorage : null);
      this.navigator = this.options.navigator || (typeof navigator !== 'undefined' ? navigator : null);
      this.BroadcastChannel = this.options.BroadcastChannel
        || (typeof BroadcastChannel !== 'undefined' ? BroadcastChannel : null);
      this.now = this.options.now || (() => Date.now());
      this.leaseMs = this.options.leaseMs || 8000;
      this.heartbeatMs = this.options.heartbeatMs || 2500;
      this.acquireSettleMs = this.options.acquireSettleMs === undefined
        ? 25
        : Math.max(0, this.options.acquireSettleMs);
      this.ownerToken = this.options.ownerToken || uuid();
      this.acquired = false;
      this.releaseResolver = null;
      this.timer = null;
      this.channel = null;
    }

    async acquire() {
      if (this.navigator && this.navigator.locks && typeof this.navigator.locks.request === 'function') {
        return new Promise((resolve, reject) => {
          this.navigator.locks.request(this.name, { ifAvailable: true }, async (lock) => {
            if (!lock) {
              resolve(false);
              return;
            }
            this.acquired = true;
            resolve(true);
            await new Promise((release) => { this.releaseResolver = release; });
          }).catch(reject);
        });
      }
      return this._acquireLease();
    }

    async _acquireLease() {
      if (!this.storage) {
        this.acquired = true;
        return true;
      }
      const key = `${this.name}.lease`;
      let existing = null;
      try {
        existing = JSON.parse(this.storage.getItem(key) || 'null');
      } catch (error) {
        existing = null;
      }
      if (
        existing
        && existing.ownerToken !== this.ownerToken
        && Number(existing.expiresAt) > this.now()
      ) {
        return false;
      }
      this.storage.setItem(key, JSON.stringify({
        ownerToken: this.ownerToken,
        expiresAt: this.now() + this.leaseMs,
      }));
      if (this.acquireSettleMs) {
        await new Promise((resolve) => setTimeout(resolve, this.acquireSettleMs));
      }
      let confirmed = null;
      try {
        confirmed = JSON.parse(this.storage.getItem(key) || 'null');
      } catch (error) {
        confirmed = null;
      }
      if (!confirmed || confirmed.ownerToken !== this.ownerToken) {
        return false;
      }
      this.acquired = true;
      if (this.BroadcastChannel) {
        this.channel = new this.BroadcastChannel(this.name);
        this.channel.onmessage = (event) => {
          const incoming = event && event.data;
          if (
            this.acquired
            && incoming
            && incoming.type === 'owner-heartbeat'
            && incoming.ownerToken !== this.ownerToken
            && Number(incoming.expiresAt) > this.now()
          ) {
            this._verifyLeaseOwnership();
          }
        };
      }
      this._heartbeat();
      this.timer = setInterval(() => this._heartbeat(), this.heartbeatMs);
      return true;
    }

    _heartbeat() {
      if (!this.acquired || !this.storage) return;
      if (!this._verifyLeaseOwnership()) return;
      const value = {
        ownerToken: this.ownerToken,
        expiresAt: this.now() + this.leaseMs,
      };
      this.storage.setItem(`${this.name}.lease`, JSON.stringify(value));
      if (this.channel) this.channel.postMessage({ type: 'owner-heartbeat', ...value });
    }

    _verifyLeaseOwnership() {
      if (!this.storage) return true;
      let existing = null;
      try {
        existing = JSON.parse(this.storage.getItem(`${this.name}.lease`) || 'null');
      } catch (error) {
        existing = null;
      }
      if (
        existing
        && existing.ownerToken !== this.ownerToken
        && Number(existing.expiresAt) > this.now()
      ) {
        this.release();
        if (typeof this.options.onLost === 'function') this.options.onLost(existing);
        return false;
      }
      return true;
    }

    release() {
      if (!this.acquired) return;
      this.acquired = false;
      if (this.timer) clearInterval(this.timer);
      this.timer = null;
      if (this.storage) {
        const key = `${this.name}.lease`;
        try {
          const existing = JSON.parse(this.storage.getItem(key) || 'null');
          if (existing && existing.ownerToken === this.ownerToken) {
            this.storage.removeItem(key);
          }
        } catch (error) {
          this.storage.removeItem(key);
        }
      }
      if (this.channel) this.channel.close();
      this.channel = null;
      if (this.releaseResolver) this.releaseResolver();
      this.releaseResolver = null;
    }
  }

  function stableIdentity(storage, key, prefix) {
    const existing = storage.getItem(key);
    if (existing) return existing;
    const created = `${prefix}${uuid()}`;
    storage.setItem(key, created);
    return created;
  }
  const api = {PlayerOwnerLock, stableIdentity};
  if (typeof module !== 'undefined') module.exports = api;
  else window.EmoPlayerOwner = api;
})();
