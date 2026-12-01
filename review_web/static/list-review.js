(() => {
  const grid = document.querySelector('.cards');
  const dialog = document.querySelector('#reject-review');
  const reasonForm = dialog.querySelector('form');
  const reason = reasonForm.elements.note;
  const error = dialog.querySelector('[role="alert"]');
  const feedback = document.querySelector('.review-feedback');
  const pending = new Map();
  let latestRevision = Number(grid.dataset.revision);
  let rejection, noticeTimer;

  function announce(message, offerRefresh = false) {
    clearTimeout(noticeTimer);
    feedback.textContent = message;
    if (offerRefresh) {
      const link = document.createElement('a');
      link.href = location.href;
      link.textContent = '刷新列表';
      feedback.append(' ',link);
    } else {
      noticeTimer = setTimeout(() => { feedback.textContent = ''; },5500);
    }
  }

  function syncButtons() {
    for (const card of grid.querySelectorAll('[data-card]')) {
      const item = pending.get(card.dataset.card);
      const busy = !!item;
      const form = card.querySelector('.card-review');
      const pass = form.elements.decision;
      const mine = form.dataset.myPass === '1';
      const approved = card.dataset.approved === '1';
      form.setAttribute('aria-busy', String(busy));
      pass.disabled = busy || mine;
      form.querySelector('[data-reject]').disabled = busy;
      pass.textContent = item?.savingPass && item.image === card.dataset.image ? '保存中…'
        : mine ? (approved ? '已通过' : '我已通过') : (approved ? '确认通过' : '通过');
    }
  }

  function applyList(page) {
    const next = page.querySelector('.cards');
    if (!next) throw new Error('列表暂时无法更新');
    if (Number(next.dataset.revision) < latestRevision) return;
    latestRevision = Number(next.dataset.revision);
    const old = new Map(Array.from(grid.querySelectorAll('[data-card]'), el => [el.dataset.card, el]));
    let position = 0;
    for (const incoming of Array.from(next.children)) {
      const existing = old.get(incoming.dataset.card);
      let card = incoming;
      if (existing && existing.dataset.image === incoming.dataset.image) {
        // Keep already loaded pictures, focus and pending controls on other cards.
        card = existing;
        card.dataset.approved = incoming.dataset.approved;
        card.dataset.rejected = incoming.dataset.rejected;
        const other = card.querySelector('[data-other-returns] details');
        const freshOther = incoming.querySelector('[data-other-returns] details');
        if (other && freshOther) freshOther.open = other.open;
        for (const selector of ['.return-reasons','[data-other-returns]']) {
          const before = card.querySelector(selector);
          const after = incoming.querySelector(selector);
          if (!before.isEqualNode(after)) before.replaceWith(after);
        }
        const currentLink = card.querySelector('.cardlink');
        const nextLink = incoming.querySelector('.cardlink');
        if (!currentLink.isEqualNode(nextLink)) currentLink.replaceWith(nextLink);
        const form = card.querySelector('.card-review');
        const fresh = incoming.querySelector('.card-review');
        form.elements.previous.value = fresh.elements.previous.value;
        form.elements.csrf.value = fresh.elements.csrf.value;
        form.action = fresh.action;
        form.dataset.subject = fresh.dataset.subject;
        form.dataset.myPass = fresh.dataset.myPass;
      } else {
        observePhotos(incoming);
      }
      const at = grid.children[position++];
      if (at !== card) grid.insertBefore(card,at || null);
    }
    while (grid.children.length > position) {
      const removed = grid.lastElementChild;
      releasePhotos(removed);
      removed.remove();
    }
    grid.dataset.revision = next.dataset.revision;
    grid.dataset.page = next.dataset.page;
    for (const selector of ['.metrics','[data-asset-size]','.filters span','[data-list-pager]']) {
      document.querySelector(selector).replaceWith(page.querySelector(selector));
    }
    const url = new URL(location.href);
    if (url.searchParams.has('page') && url.searchParams.get('page') !== next.dataset.page) {
      url.searchParams.set('page',next.dataset.page);
      history.replaceState(null,'',url);
    }
    syncButtons();
  }

  function target(form) {
    const card = form.closest('[data-card]');
    return {key:card.dataset.card, image:card.dataset.image, card, form, subject:form.dataset.subject, url:form.action,
            data:new FormData(form), index:Array.from(grid.children).indexOf(card)};
  }

  function showDecision(item, result) {
    const {card, form} = item;
    const status = card.querySelector('[data-picture-status]');
    const progress = card.querySelector('[data-reviewed]');
    const complete = state => state === '已通过' || state === '需修改';
    if (progress) {
      const reviewed = Number(progress.dataset.reviewed) + Number(complete(result.status)) - Number(complete(status.textContent));
      progress.dataset.reviewed = reviewed;
      progress.textContent = '已审 ' + reviewed + ' 张';
    }
    status.textContent = result.status;
    card.dataset.approved = result.status === '已通过' ? '1' : '0';
    card.dataset.rejected = result.status === '需修改' ? '1' : '0';
    form.dataset.myPass = result.myPass ? '1' : '0';
    form.elements.previous.value = result.previous;
    const block = card.querySelector('.return-reasons');
    const notes = result.reasons.map(({reviewer,note}) => {
      const entry = document.createElement('li');
      const author = document.createElement('b');
      const body = document.createElement('p');
      author.textContent = reviewer || '审核员';
      body.textContent = note;
      entry.append(author,body);
      return entry;
    });
    block.querySelector('ul').replaceChildren(...notes);
    block.hidden = !notes.length;
    syncButtons();
  }

  async function submit(item, decision, note = '') {
    if (pending.has(item.key)) return;
    item.savingPass = decision === 'pass';
    pending.set(item.key,item);
    syncButtons();
    const rejecting = decision === 'changes';
    if (rejecting) {
      error.hidden = true;
      for (const control of reasonForm.elements) control.disabled = true;
    }
    let saved = false;
    try {
      item.data.set('decision',decision);
      item.data.set('note',note);
      announce('正在保存：' + item.subject);
      const response = await fetch(item.url, {method:'POST',body:item.data,headers:{'X-Review-List':'2'}});
      if (response.status !== 200 || response.redirected) {
        if (response.status === 409) throw new Error('图片或审核意见已更新，请刷新列表后重新核对。');
        if (response.status === 403 || response.redirected) throw new Error('登录或剧集授权已变更，请刷新列表。');
        throw new Error('未能确认保存结果，请重试或刷新列表核对。');
      }
      saved = true;
      item.savingPass = false;
      const decisionResult = await response.json();
      const approved = decisionResult.status === '已通过';
      const stamped = approved || decisionResult.status === '需修改';
      const current = item.card.isConnected && item.card.dataset.image === item.image;
      const confirmedAt = performance.now();
      if (decisionResult.revision >= latestRevision) {
        latestRevision = decisionResult.revision;
        if (current) showDecision(item,decisionResult);
      }
      if (rejecting) {
        for (const control of reasonForm.elements) control.disabled = false;
        dialog.close();
      }
      const list = await fetch(location.href);
      if (!list.ok) throw new Error('列表暂时无法更新');
      const page = new DOMParser().parseFromString(await list.text(),'text/html');
      const nextCard = Array.from(page.querySelectorAll('[data-card]')).find(card => card.dataset.card === item.key);
      const movingOn = nextCard?.dataset.image !== item.image;
      if (stamped && current && movingOn) {
        // Leave time to see the stamp on the submitted picture before the list advances.
        const remaining = 900 - (performance.now() - confirmedAt);
        if (remaining > 0) await new Promise(resolve => setTimeout(resolve,remaining));
      }
      applyList(page);
      const result = rejecting ? '已记录不通过原因' : approved ? '已通过' : '已记录你的通过意见';
      const nextPending = nextCard?.querySelector('.state')?.textContent.trim();
      const next = movingOn && nextPending ? '，当前显示' + nextPending : '';
      announce(item.subject + ' · ' + result + next);
    } catch (err) {
      const message = saved ? '审核意见已保存，列表暂时未更新。' :
        (err instanceof TypeError ? '连接中断，请刷新列表核对保存结果。' : err.message);
      announce(message,true);
      if (!saved && rejecting) {
        error.textContent = message;
        error.hidden = false;
      }
    } finally {
      pending.delete(item.key);
      syncButtons();
      if (rejecting && rejection === item) {
        for (const control of reasonForm.elements) control.disabled = false;
        if (dialog.open) reason.focus();
      }
      if (saved && document.activeElement === document.body) {
        const neighbor = grid.children[Math.min(item.index,grid.children.length-1)];
        (neighbor?.querySelector('.cardlink') || document.querySelector('.filters button')).focus({preventScroll:true});
      }
    }
  }

  grid.addEventListener('submit',event => {
    event.preventDefault();
    if (!event.target.elements.decision.disabled) submit(target(event.target),'pass');
  });
  grid.addEventListener('click',event => {
    const button = event.target.closest('[data-reject]');
    if (!button) return;
    rejection = target(button.form);
    dialog.querySelector('[data-subject-label]').textContent = rejection.subject;
    reasonForm.reset();
    reason.setCustomValidity('');
    error.hidden = true;
    dialog.showModal();
    reason.focus();
  });
  reason.addEventListener('input',() => reason.setCustomValidity(''));
  reasonForm.addEventListener('submit',event => {
    event.preventDefault();
    if (!reason.value.trim()) {
      reason.setCustomValidity('请填写不通过原因');
      reason.reportValidity();
      return;
    }
    submit(rejection,'changes',reason.value.trim());
  });
  dialog.querySelector('[data-cancel]').onclick = () => dialog.close();
  dialog.addEventListener('cancel',event => {
    if (rejection && pending.has(rejection.key)) event.preventDefault();
  });
})();
