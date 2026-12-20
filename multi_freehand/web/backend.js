'use strict';
window.backendTarget = document.querySelector('meta[name="mfh-target"]').content;
let switchingTarget = false;
const draftKey = 'mfh.draft.' + document.querySelector('meta[name="mfh-target"]').dataset.scope + location.pathname;
function switchTarget() {
  if (switchingTarget) return;
  switchingTarget = true;
  const composer = document.querySelector('#input,#text');
  try {
    if (composer?.value) sessionStorage.setItem(draftKey, composer.value);
    else sessionStorage.removeItem(draftKey);
  } catch {}
  const url = new URL(location.href);
  url.searchParams.delete('conversation');
  url.searchParams.delete('account');
  url.searchParams.delete('draft');
  url.hash = document.querySelector('#pluginsDialog[open]') ? 'panel=plugins' : '';
  history.replaceState(null, '', url);
  location.reload();
}
document.addEventListener('DOMContentLoaded', () => {
  if (!backendTarget) return;
  try {
    const text = sessionStorage.getItem(draftKey);
    if (text) {
      document.querySelector('#input,#text').value = text;
      sessionStorage.removeItem(draftKey);
    }
  } catch {}
});
async function instanceFetch(path, options = {}) {
  if (!backendTarget) return fetch(path, options);
  const response = await fetch(path, {...options, headers: {...options.headers, 'X-MFH-Target': backendTarget}});
  const current = response.headers.get('X-MFH-Target');
  if (current && current !== backendTarget) {
    try {localStorage.setItem('multi-freehand.target', current);} catch {}
    switchTarget();
  }
  if (switchingTarget) throw new Error('Instance changed');
  return response;
}
window.addEventListener('storage', event => {
  if (backendTarget && event.key === 'multi-freehand.target' && event.newValue !== backendTarget) switchTarget();
});

// Keep outgoing rows visible while accepted deliveries wait for a turn_start.
// Page-local, like the history cache: a backend switch discards this state.
window.chatOutbox = (() => {
  let sequence = 0, pending = [];
  return {
    begin(conversation, text) {
      const row = {id:'outgoing:' + ++sequence, conversation_id:conversation,
        role:'user', text, at:new Date().toISOString(), status:'sending'};
      pending.push(row);
      return row;
    },
    accept(row, result) {
      row.delivery_id = result.id;
      row.conversation_id = result.conversationId;
      row.status = 'accepted';
    },
    fail(row, error) { row.status = 'failed'; row.error = error.message; },
    merge(conversation, history) {
      const ids = new Set(history.filter(row => row.role === 'user').map(row => row.delivery_id).filter(Boolean));
      pending = pending.filter(row => row.conversation_id !== conversation || !row.delivery_id || !ids.has(row.delivery_id));
      return history.concat(pending.filter(row => row.conversation_id === conversation));
    }
  };
})();
