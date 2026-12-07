// A chain's form: Check shows what a run with these values would do; Real run runs the chain.
//
// The server draws the form, one field per parameter, and the buttons. This wires them. Only the
// values changed from the chain file's defaults are sent, so an untouched form asks for the plan
// the command shows with no --set. A real run first lists every write of every pipeline and asks
// for the chain's name to be typed. While it runs, each line the run reports is added below, and
// live.js colours the graph by what each pipeline is doing. A run started from the command line is
// followed the same way. When it ends the page is loaded again, so the graph and the last run show it.
//
// Text from the data only ever goes in through textContent.
(() => {
  const section = document.querySelector('section.chainrun[data-chain]');
  if (!section) return;
  const chain = section.dataset.chain;
  const tokenTag = document.querySelector('meta[name="run-token"]');
  const token = tokenTag ? tokenTag.content : '';
  const base = '/' + encodeURIComponent(chain) + '/';
  const planBox = section.querySelector('.plan');
  const stateLine = section.querySelector('.state');
  const lines = section.querySelector('ol.lines');
  const form = section.querySelector('form.params');
  if (form) form.addEventListener('submit', e => e.preventDefault());

  function el(tag, text, className) {
    const made = document.createElement(tag);
    if (text !== undefined && text !== null) made.textContent = text;
    if (className) made.className = className;
    return made;
  }

  function busy(on) {
    for (const button of section.querySelectorAll('[data-chain-act]')) button.disabled = on;
  }

  // The values that differ from the defaults, each as text, by parameter name.
  function values() {
    const changed = {};
    for (const input of section.querySelectorAll('[data-param]')) {
      const value = input.dataset.kind === 'checkbox' ? (input.checked ? 'true' : 'false') : input.value;
      if (value !== input.dataset.default) changed[input.dataset.param] = value;
    }
    return changed;
  }

  async function fetchPlan(changed) {
    const query = new URLSearchParams();
    for (const [name, value] of Object.entries(changed)) query.append('set.' + name, value);
    const answer = await fetch(base + 'api/plan?' + query.toString(), { headers: { 'X-Run-Token': token } });
    const plan = await answer.json();
    if (!answer.ok) throw new Error(plan.error || ('the viewer answered ' + answer.status));
    return plan;
  }

  // Every write of every pipeline, one table per pipeline, in run order.
  function writesOf(plan) {
    const box = el('div', null, 'writes');
    for (const member of plan.members) {
      const after = member.after.length ? 'after ' + member.after.join(', ') : 'first';
      box.append(el('h3', member.pipeline + ' (' + after + ')'));
      if (!member.writes.length) { box.append(el('p', 'Writes nothing.', 'none')); continue; }
      const table = el('table');
      const head = table.createTHead().insertRow();
      for (const title of ['step', 'what', 'target', 'detail']) head.append(el('th', title));
      const body = table.createTBody();
      for (const write of member.writes) {
        const row = body.insertRow();
        for (const text of [write.step, write.tool + ' (' + write.kind + ')', write.target, write.detail])
          row.append(el('td', text));
      }
      box.append(table);
    }
    return box;
  }

  function aboutValues(plan) {
    const parts = Object.entries(plan.values).map(([name, value]) =>
      name + ' = ' + value + (plan.asked.includes(name) ? ' (given for this run)' : ''));
    for (const one of plan.taken || [])
      parts.push(one.name + ' ' + one.from + ', checked with ' + one.example);
    for (const one of plan.derived || [])
      parts.push(one.name + ' = ' + (one.set_when_run_starts ? 'set when the run starts' : one.value)
        + ' (worked out from ' + one.expression + ')');
    const said = parts.length ? 'Values: ' + parts.join(', ') + '.' : 'This chain has no parameters.';
    const checks = (plan.checks || []).map((one) => one.name + ' (' + one.expression + ') ' + one.said);
    return checks.length ? said + ' Checks: ' + checks.join(', ') + '.' : said;
  }

  function aboutToday(plan) {
    if (!plan.today) return null;
    return 'today() gives ' + plan.today.date + ' in every pipeline'
      + (plan.today.time_zone ? ' (' + plan.today.time_zone + ').' : '.');
  }

  function showPlan(plan) {
    const shown = [];
    if (plan.problem) shown.push(el('pre', plan.problem, 'message'));
    if (plan.order.length) {
      shown.push(el('p', aboutValues(plan)));
      const today = aboutToday(plan);
      if (today) shown.push(el('p', today));
      const at = plan.max_parallel === 1 ? '1 pipeline at a time' : 'up to ' + plan.max_parallel + ' pipelines at a time';
      shown.push(el('p', 'Runs ' + at + ', in this order: ' + plan.order.join(', ') + '. A real run writes:'));
      shown.push(writesOf(plan));
    }
    shown.push(el('p', 'Nothing was run.', 'hint'));
    planBox.replaceChildren(...shown);
  }

  async function check() {
    busy(true);
    stateLine.textContent = 'Checking the chain.';
    try {
      showPlan(await fetchPlan(values()));
      stateLine.textContent = '';
    } catch (err) {
      stateLine.textContent = String(err.message || err);
    }
    busy(false);
  }

  async function post(payload) {
    const answer = await fetch('/api/run-chain', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Run-Token': token },
      body: JSON.stringify(payload),
    });
    let body = {};
    try { body = await answer.json(); } catch (err) { body = { error: 'the viewer answered ' + answer.status }; }
    return { status: answer.status, body: body };
  }

  // The real run: every write shown, then the reader types the chain's name before anything runs.
  async function real() {
    const changed = values();
    let plan;
    busy(true);
    try {
      plan = await fetchPlan(changed);
    } catch (err) {
      stateLine.textContent = String(err.message || err);
      busy(false);
      return;
    }
    busy(false);
    if (plan.problem) { showPlan(plan); return; }

    const dialog = el('dialog', null, 'confirm');
    const heading = el('h2', 'A real run of chain ' + chain + ' writes these');
    const intro = el('p', aboutValues(plan));
    const today = aboutToday(plan);
    const writes = el('div');
    writes.append(writesOf(plan));
    const label = el('label', "Type the chain's name, " + chain + ', to confirm: ');
    const typed = el('input');
    typed.type = 'text';
    typed.autocomplete = 'off';
    label.append(typed);
    const said = el('p', null, 'said');
    const cancel = el('button', 'Cancel');
    cancel.type = 'button';
    const go = el('button', 'Run the chain', 'real');
    go.type = 'button';
    go.disabled = true;
    const buttons = el('p', null, 'buttons');
    buttons.append(cancel, go);
    dialog.append(heading, intro);
    if (today) dialog.append(el('p', today));
    dialog.append(writes, label, said, buttons);

    typed.addEventListener('input', () => { go.disabled = typed.value !== chain; });
    cancel.addEventListener('click', () => dialog.close());
    dialog.addEventListener('close', () => dialog.remove());
    go.addEventListener('click', async () => {
      go.disabled = true;
      const answer = await post({
        chain: chain, parameters: changed, confirm: typed.value, digest: plan.digest,
        today: plan.today ? plan.today.date : null,
      });
      if (answer.status === 202) { dialog.close(); watch(); return; }
      said.textContent = answer.body.error || 'The run did not start.';
      // What the chain runs or writes changed since it was shown: show the new list and ask again.
      if (answer.body.plan && answer.body.plan.digest) {
        plan = answer.body.plan;
        writes.replaceChildren(writesOf(plan));
        intro.textContent = aboutValues(plan);
        typed.value = '';
      }
    });
    document.body.append(dialog);
    dialog.showModal();
    typed.focus();
  }

  async function watch() {
    busy(true);
    let since = 0;
    stateLine.textContent = 'The chain is running.';
    for (;;) {
      let now;
      try {
        const answer = await fetch(base + 'api/progress?since=' + since, { headers: { 'X-Run-Token': token } });
        now = await answer.json();
        if (!answer.ok) throw new Error(now.error || ('the viewer answered ' + answer.status));
      } catch (err) {
        stateLine.textContent = 'The viewer stopped answering: ' + String(err.message || err);
        busy(false);
        return;
      }
      for (const line of now.lines) lines.append(el('li', line));
      since = now.next;
      // live.js colours each pipeline on the graph and shows the step each running one is on.
      if (window.etlLive) window.etlLive.chain(chain, now.live);
      if (now.state === 'running' && now.live && now.live.state === 'running') stateLine.textContent = now.live.line;
      if (now.state === 'idle') { stateLine.textContent = ''; busy(false); return; }
      // A refused run saved nothing, so loading the page again would only lose the reason.
      if (now.state === 'refused') {
        stateLine.textContent = 'The chain\'s run was refused. ' + (now.message || '');
        busy(false);
        return;
      }
      if (now.state !== 'running') {
        stateLine.textContent = 'The chain\'s run ' + now.state + '.' + (now.message ? ' ' + now.message : '')
          + ' Loading it.';
        setTimeout(() => location.reload(), 1200);
        return;
      }
      await new Promise(done => setTimeout(done, 500));
    }
  }

  section.addEventListener('click', e => {
    const button = e.target.closest('[data-chain-act]');
    if (!button || button.disabled) return;
    if (button.dataset.chainAct === 'real') real(); else check();
  });

  if (section.dataset.running === '1') watch();
})();
