// What a click on one finding sends, for Today and for the card page (POST /api/decision).
// fix, later and wontfix are a verdict whose note starts with the word, then "| conditions".
// ask sends asked with the question as the note (it needs one). undo sends reopened.
// Returns null when the click can't be sent yet (an ask with no question).
function findingBody(path, item, sha, act, note) {
  const n = (note || '').trim();
  const base = {path: path, item: item, sha: sha};
  if (act === 'fix' || act === 'later' || act === 'wontfix') return Object.assign(base, {action: 'verdict', note: act + (n ? ' | ' + n : '')});
  if (act === 'ask') return n ? Object.assign(base, {action: 'asked', note: n}) : null;
  if (act === 'undo') return Object.assign(base, {action: 'reopened', note: ''});
  return null;
}
