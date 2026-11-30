// An action's page: the form, Preview, Run, and the command's output as it comes.
//
// A real run asks for the action's name to be typed. When the action has a preview, Run opens only
// after a preview with the same inputs ended well; the server checks the same thing again.
//
// Text from the data only ever goes in through textContent.
(() => {
  const tokenTag = document.querySelector('meta[name="run-token"]');
  const token = tokenTag ? tokenTag.content : '';
  const data = JSON.parse(document.getElementById('page-data').textContent);
  const name = data.action;
  const base = '/actions/' + encodeURIComponent(name) + '/';
  const status = document.querySelector('.status');
  const output = document.querySelector('pre.output');
  const previewButton = document.querySelector('[data-act="preview"]');
  const runButton = document.querySelector('[data-act="real"]');
  const fields = Array.from(document.querySelectorAll('[data-input]'));

  let running = false;
  let approved = null; // {id, inputs} of the last preview that ended well
  let shownKind = null;
  let next = 0;

  function values() {
    const found = {};
    for (const field of fields) found[field.dataset.input] = field.type === 'checkbox' ? field.checked : field.value;
    return found;
  }

  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

  function buttons() {
    if (previewButton) previewButton.disabled = running || !data.runs;
    if (!runButton) return;
    const ready = !data.preview || (approved && same(approved.inputs, values()));
    runButton.disabled = running || !data.runs || !ready;
    runButton.title = ready ? '' : 'Preview with these inputs first. Run opens when the preview ends well.';
  }

  function say(text, outcome) {
    status.textContent = text;
    status.className = 'status' + (outcome ? ' ' + outcome : '');
  }

  const when = text => (text ? text.slice(0, 16).replace('T', ' ') : '');
  const kindWord = kind => (kind === 'preview' ? 'preview' : 'real run');

  function describe(now) {
    if (now.state === 'running') return ['Running a ' + kindWord(now.kind) + '. Its output appears below as it comes.', null];
    const code = now.exit_code === null || now.exit_code === undefined ? '' : ' (exit code ' + now.exit_code + ')';
    const said = now.message ? ' ' + now.message : '';
    const head = now.saved ? 'The last ' + kindWord(now.kind) + ', started ' + when(now.started) + ', ' : 'The ' + kindWord(now.kind) + ' ';
    if (now.state === 'finished') {
      let tail = '';
      if (now.kind === 'preview' && runButton) tail = ' To run it for real with these inputs, click Run.';
      return [head + 'finished' + code + '.' + tail, 'finished'];
    }
    return [head + now.state + code + '.' + said, now.state];
  }

  function show(now) {
    if (now.kind !== shownKind || now.first > next) {
      output.textContent = '';
      next = now.first;
      // Only the last lines of a long run are kept: say how many came before them.
      if (now.first > 0) {
        output.hidden = false;
        output.append(document.createTextNode('[' + now.first + ' earlier lines were not kept]\n'));
      }
    }
    shownKind = now.kind;
    if (now.lines.length) {
      output.hidden = false;
      output.append(document.createTextNode(now.lines.join('\n') + '\n'));
      output.scrollTop = output.scrollHeight;
    }
    next = now.next;
    approved = now.approved;
    const [text, outcome] = describe(now);
    say(text, outcome);
  }

  async function progress(since) {
    const answer = await fetch(base + 'api/progress?since=' + since, { headers: { 'X-Run-Token': token } });
    const body = await answer.json();
    if (!answer.ok) throw new Error(body.error || 'the viewer answered ' + answer.status);
    return body;
  }

  async function watch(since) {
    running = true;
    buttons();
    for (;;) {
      let now;
      try {
        now = await progress(since);
      } catch (err) {
        say('The viewer stopped answering: ' + (err.message || err), 'failed');
        break;
      }
      if (now.state === 'idle') break;
      show(now);
      since = now.next;
      if (now.state !== 'running') break;
      await new Promise(done => setTimeout(done, 400));
    }
    running = false;
    buttons();
  }

  async function post(payload) {
    const answer = await fetch('/api/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Run-Token': token },
      body: JSON.stringify(payload),
    });
    let body = {};
    try { body = await answer.json(); } catch (err) { body = { error: 'the viewer answered ' + answer.status }; }
    return { status: answer.status, body: body };
  }

  async function start(kind, extra) {
    const answer = await post(Object.assign({ action: name, kind: kind, inputs: values() }, extra || {}));
    if (answer.status !== 202) return answer.body.error || 'The action did not start.';
    output.textContent = '';
    output.hidden = true;
    shownKind = null;
    next = 0;
    watch(0);
    return null;
  }

  async function preview() {
    previewButton.disabled = true;
    say('Starting the preview.');
    const refused = await start('preview');
    if (refused) { say(refused, 'refused'); buttons(); }
  }

  function confirmRun() {
    const dialog = document.createElement('dialog');
    dialog.className = 'confirm';
    const heading = document.createElement('h2');
    heading.textContent = 'Run ' + data.title + ' for real';
    const told = document.createElement('p');
    told.textContent = data.preview
      ? 'The preview with these inputs printed what is below. Check it, then type the action’s name.'
      : 'This runs the command for real. Type the action’s name to go ahead.';
    dialog.append(heading, told);
    if (data.preview && output.textContent) {
      const shown = document.createElement('pre');
      shown.className = 'output';
      shown.textContent = output.textContent.split('\n').slice(-40).join('\n');
      dialog.append(shown);
    }
    const label = document.createElement('label');
    label.textContent = 'Type the action name, ' + name + ', to confirm: ';
    const typed = document.createElement('input');
    typed.type = 'text';
    typed.autocomplete = 'off';
    label.append(typed);
    const said = document.createElement('p');
    said.className = 'said';
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.textContent = 'Cancel';
    const go = document.createElement('button');
    go.type = 'button';
    go.className = 'real';
    go.textContent = 'Run it';
    go.disabled = true;
    const row = document.createElement('p');
    row.className = 'buttons';
    row.append(cancel, go);
    dialog.append(label, said, row);

    typed.addEventListener('input', () => { go.disabled = typed.value !== name; });
    cancel.addEventListener('click', () => dialog.close());
    dialog.addEventListener('close', () => dialog.remove());
    go.addEventListener('click', async () => {
      go.disabled = true;
      const refused = await start('real', { confirm: typed.value, preview: approved ? approved.id : null });
      if (!refused) { dialog.close(); return; }
      said.textContent = refused;
    });
    document.body.append(dialog);
    dialog.showModal();
    typed.focus();
  }

  if (previewButton) previewButton.addEventListener('click', preview);
  if (runButton) runButton.addEventListener('click', confirmRun);
  for (const field of fields) {
    field.addEventListener('input', buttons);
    field.addEventListener('change', buttons);
  }
  buttons();
  watch(0);
})();
