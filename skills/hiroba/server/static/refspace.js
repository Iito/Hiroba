// Loaded after ref.js on a hub with spaces only. Every call the Reference page makes names the space it is about:
// the entry's own on an entry page, the one the list is kept to on the search page (none: every space). A form that
// has its own space field (a new entry) keeps it.
(function(){
  const here = () => (document.getElementById('rf-space') || {}).value || '';
  const post = refPost;
  refPost = (path, body) => post(path, Object.assign(here() ? {space: here()} : {}, body));
  refSave = async (formId, extra) => {
    const o = Object.assign(refForm(formId), extra || {});
    if(o.version !== undefined) o.version = o.version === '' ? null : Number(o.version);
    const res = await refPost('/api/refui/save', o);
    if(res) location.href = '/ref/' + res.kind + '/' + res.id + (res.space ? '?space=' + encodeURIComponent(res.space) : '');
  };
})();
