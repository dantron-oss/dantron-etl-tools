// Live progress: which step a pipeline's run is on, and which pipeline a chain's run is on.
//
// The server reads each run's live file and answers with what to show: a line, each step's or each
// pipeline's state, and the rows in and out of each step that has ended. runbar.js and chainrun.js
// hand each answer they poll to window.etlLive. This marks the step graph or the chain's graph and
// fills the live box below the run buttons. Counts only: the live file holds no row values.
//
// Text from the data only ever goes in through textContent.
(() => {
  const LIVE = /^live-/;

  function el(tag, text, className) {
    const made = document.createElement(tag);
    if (text !== undefined && text !== null) made.textContent = text;
    if (className) made.className = className;
    return made;
  }

  const stateClass = state => 'live-' + String(state).replace(/ /g, '-');

  function unmark(node) {
    for (const name of [...node.classList]) if (LIVE.test(name)) node.classList.remove(name);
  }

  // One item per step that has ended or is running, with its rows in and out.
  function stepItems(steps) {
    return steps.filter(one => one.state !== 'waiting').map(one => {
      const item = el('li', one.step + (one.counts ? ': ' + one.counts : '') + (one.state === 'running' ? ' (running)' : ''),
        stateClass(one.state));
      item.dataset.step = one.step;
      return item;
    });
  }

  function fillList(list, steps) {
    list.replaceChildren(...stepItems(steps));
    list.scrollTop = list.scrollHeight;
  }

  // A step's box on the run's page, when the page draws one with that id.
  function stepNode(step) {
    return document.getElementById('node-' + step);
  }

  // The counts under a step's box on the graph, made the first time.
  function countLabel(node, text) {
    let label = node.querySelector('text.nlive');
    if (!text) { if (label) label.remove(); return; }
    if (!label) {
      const box = node.querySelector('.nbox');
      if (!box) return;
      label = document.createElementNS('http://www.w3.org/2000/svg', 'text');
      label.setAttribute('class', 'nlive');
      label.setAttribute('x', String(Number(box.getAttribute('x')) + 12));
      label.setAttribute('y', String(Number(box.getAttribute('y')) + Number(box.getAttribute('height')) + 14));
      node.append(label);
    }
    label.textContent = text;
  }

  function markGraph(view) {
    for (const node of document.querySelectorAll('.node[id^="node-"]')) { unmark(node); countLabel(node, ''); }
    if (!view) return;
    for (const one of view.steps) {
      const node = stepNode(one.step);
      if (!node) continue;
      // While a run goes every step is marked; once it has ended, only the step it failed at.
      if (view.state === 'running' && one.state !== 'waiting') {
        node.classList.add(stateClass(one.state));
        countLabel(node, one.counts);
      } else if (one.state === 'failed') {
        node.classList.add(stateClass('failed'));
      }
    }
  }

  function pipeline(name, view) {
    markGraph(view);
    for (const box of document.querySelectorAll('[data-live="' + CSS.escape(name) + '"]')) {
      box.hidden = !view;
      if (!view) continue;
      box.dataset.state = view.state;
      const line = box.querySelector('.liveline');
      line.replaceChildren(el('span', view.line));
      if (view.state !== 'running' && view.open) {
        const link = el('a', 'Open the saved run', 'liveopen');
        link.href = view.open;
        line.append(' ', link);
      }
      if (view.state !== 'running' && view.view_command) line.append(' ', el('code', view.view_command, 'livecmd'));
      fillList(box.querySelector('ol.livesteps'), view.steps);
      // The live list says what the run bar's own list says, with the rows in as well.
      for (const list of document.querySelectorAll('ol.steps[data-steps="' + CSS.escape(name) + '"]')) list.hidden = true;
    }
  }

  function chain(name, view) {
    const shown = view && (view.state === 'running' || view.state === 'stopped') ? view : null;
    const members = new Map(shown ? shown.members.map(one => [one.pipeline, one]) : []);
    for (const node of document.querySelectorAll('.chain-graph .node[data-pipeline]')) {
      const member = members.get(node.dataset.pipeline);
      if (!member) continue;
      unmark(node);
      node.classList.add(stateClass(member.state));
      const said = node.querySelector('.nstate');
      if (said) said.textContent = member.label;
    }
    for (const box of document.querySelectorAll('[data-live-chain="' + CSS.escape(name) + '"]')) {
      box.hidden = !view;
      if (!view) continue;
      box.dataset.state = view.state;
      const parts = [el('p', view.line + (view.state !== 'running' && view.saved_to ? ' Saved to ' : ''), 'liveline')];
      if (view.state !== 'running' && view.saved_to) {
        parts[0].append(el('code', view.saved_to, 'livesaved'), '.');
      }
      for (const member of view.members) {
        if (member.state !== 'running' || !member.line) continue;
        const one = el('div', null, 'livemember');
        one.dataset.pipeline = member.pipeline;
        const list = el('ol', null, 'livesteps');
        one.append(el('p', member.line), list);
        fillList(list, member.steps);
        parts.push(one);
      }
      box.replaceChildren(...parts);
    }
  }

  window.etlLive = { pipeline: pipeline, chain: chain };

  // A run that ended at a failed step: mark that step on the graph as the page opens. The script runs
  // after the page's markup, so the graph is there.
  for (const box of document.querySelectorAll('[data-live][data-failed-step]')) {
    const node = stepNode(box.dataset.failedStep);
    if (node) node.classList.add(stateClass('failed'));
  }
})();
