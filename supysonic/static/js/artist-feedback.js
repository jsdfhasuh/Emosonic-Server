// The artist editor and the two review forms use the same server messages.
const artistMessagesZh = new Map([
  ['artist metadata updated', '艺人资料已更新。'],
  ['artist updated', '艺人资料已更新。'],
  ['primary artist updated', '主要艺人已更新。'],
  ['primary artist and metadata updated', '主要艺人和资料已更新。'],
  ['no change needed', '无需更改。'],
  ['Invalid artist image', '图片无法读取，请重新选择。'],
  ['Invalid artist metadata', '原艺人资料无法读取，请检查后重试。'],
  ['Could not save artist metadata', '无法写入艺人资料，请稍后重试。'],
  ['Primary artist must be different from the current artist', '请选择其他艺人作为主要艺人。'],
  ['Primary artist mapping contains a cycle', '主要艺人关联出现循环，请重新选择。']
]);

function setArtistFeedback(node, message) {
  const chinese = artistMessagesZh.get(message) || message;
  node.dataset.i18nEn = message;
  node.dataset.i18nZh = chinese;
  node.textContent = typeof i18nText === 'function' ? i18nText(message, chinese) : message;
}
