const queue = [];
if (document.querySelector('[data-catalog-loading]')) {
  setTimeout(() => location.reload(),2000);
}
let running = 0;
const zoom = document.querySelector('#zoom');
async function fetchPhoto(url, visible, signal) {
  let delay = 180;
  while (visible()) {
    const response = await fetch(url, {headers: {Prefer: 'respond-async'}, signal});
    if (response.status === 202) {
      await new Promise(resolve => setTimeout(resolve, delay));
      delay = Math.min(delay * 2, 1200);
      continue;
    }
    if (!response.ok || !response.headers.get('Content-Type')?.startsWith('image/')) {
      throw new Error('图片读取失败');
    }
    return response.blob();
  }
  return null;
}
async function loadPhoto(img) {
  const retry = img.closest('.photo').querySelector('.retry');
  retry.hidden = true;
  const url = img.dataset.photo + (img.dataset.retry ? '&retry=' + Date.now() : '');
  try {
    if (img.hasAttribute('data-direct')) {
      if (!img.isConnected || img.dataset.visible !== 'yes') { img.dataset.phase = ''; return; }
      img.src = url;
      await img.decode();
      img.dataset.phase = 'done';
      return;
    }
    const blob = await fetchPhoto(url, () => img.dataset.visible === 'yes');
    if (blob && img.isConnected) {
      img.src = URL.createObjectURL(blob);
      await img.decode();
      img.dataset.phase = 'done';
      return;
    }
    img.dataset.phase = '';
  } catch {
    if (img.src.startsWith('blob:')) URL.revokeObjectURL(img.src);
    img.removeAttribute('src');
    img.dataset.phase = 'error';
    retry.hidden = false;
  } finally {
    running--;
    pump();
  }
}
function enqueue(img) {
  if (img.dataset.phase === 'queued' || img.dataset.phase === 'loading') return;
  img.dataset.phase = 'queued';
  queue.push(img);
  pump();
}
function pump() {
  while (running < 6 && queue.length) {
    const img = queue.shift();
    if (img.dataset.phase !== 'queued') continue;
    running++;
    img.dataset.phase = 'loading';
    loadPhoto(img);
  }
}
const observer = new IntersectionObserver(entries => {
  for (const {isIntersecting, target} of entries) {
    target.dataset.visible = isIntersecting ? 'yes' : 'no';
    if (isIntersecting && !['done','error'].includes(target.dataset.phase)) enqueue(target);
    else if (!isIntersecting && target.dataset.phase === 'queued') {
      queue.splice(queue.indexOf(target),1);
      target.dataset.phase = '';
    }
  }
});
function observePhotos(root) {
  root.querySelectorAll('[data-photo]').forEach(img => observer.observe(img));
}
function releasePhotos(root) {
  root.querySelectorAll('[data-photo]').forEach(img => {
    observer.unobserve(img);
    img.dataset.visible = 'no';
    img.dataset.phase = '';
    if (img.src.startsWith('blob:')) URL.revokeObjectURL(img.src);
  });
}
observePhotos(document);
const zoomImage = zoom.querySelector('img');
const zoomStatus = zoom.querySelector('[data-status]');
const sizeButton = zoom.querySelector('[data-size]');
const retryZoom = zoom.querySelector('[data-zoom-retry]');
let zoomRequest, zoomBlob, currentPhoto;
function resetZoom() {
  zoomRequest?.abort();
  zoomImage.removeAttribute('src');
  zoomImage.hidden = true;
  if (zoomBlob) URL.revokeObjectURL(zoomBlob);
  zoomBlob = null;
  sizeButton.disabled = true;
  sizeButton.setAttribute('aria-pressed','false');
  sizeButton.textContent = '原始大小';
  zoom.classList.remove('actual-size');
  retryZoom.hidden = true;
}
async function openPhoto(button) {
  resetZoom();
  currentPhoto = button;
  const img = button.querySelector('img');
  const controller = new AbortController();
  zoomRequest = controller;
  zoom.querySelector('#zoom-title').textContent = img.alt;
  zoomImage.alt = img.alt;
  zoomStatus.textContent = '正在加载大图…';
  if (!zoom.open) zoom.showModal();
  try {
    if (img.hasAttribute('data-direct')) {
      zoomImage.referrerPolicy = 'no-referrer';
      zoomImage.src = button.dataset.full;
    } else if (img.dataset.phase === 'done' && img.dataset.photo === button.dataset.full) {
      zoomImage.src = img.src;
    } else {
      const blob = await fetchPhoto(button.dataset.full, () => !controller.signal.aborted, controller.signal);
      if (!blob || controller.signal.aborted) return;
      zoomBlob = URL.createObjectURL(blob);
      zoomImage.src = zoomBlob;
    }
    await zoomImage.decode();
    if (controller.signal.aborted) return;
    zoomImage.hidden = false;
    sizeButton.disabled = false;
    zoomStatus.textContent = '';
  } catch {
    if (controller.signal.aborted) return;
    zoomStatus.textContent = '大图加载失败。';
    retryZoom.hidden = false;
  }
}
document.addEventListener('click',event => {
  const button = event.target.closest('.photo-open, .photo .retry');
  if (!button) return;
  if (button.classList.contains('photo-open')) openPhoto(button);
  else {
    const img = button.closest('.photo').querySelector('[data-photo]');
    img.dataset.retry = '1';
    enqueue(img);
  }
});
sizeButton.onclick = () => {
  const actual = zoom.classList.toggle('actual-size');
  sizeButton.setAttribute('aria-pressed',String(actual));
  sizeButton.textContent = actual ? '适应窗口' : '原始大小';
};
retryZoom.onclick = () => openPhoto(currentPhoto);
zoom.addEventListener('close',resetZoom);
zoom.querySelector('[data-close]').onclick=()=>zoom.close();
document.querySelectorAll('button[value="changes"]').forEach(btn => {
  btn.onclick=e=>{
    const input=btn.form.elements.note;
    if (!input.value.trim()) {e.preventDefault(); input.setCustomValidity('请填写具体修改意见'); input.reportValidity();}
    input.oninput=()=>input.setCustomValidity('');
  };
});
document.querySelectorAll('.stack button[value="pass"]').forEach(btn => {
  btn.onclick = () => btn.form.elements.note.setCustomValidity('');
});

const search = document.querySelector('[data-project-search]');
if (search) {
  const input = search.elements.q;
  let timer, pending;
  function scheduleSearch(event) {
    clearTimeout(timer);
    pending?.abort();
    const previous = document.querySelector('[data-project-results]');
    previous.inert = true;
    if (event.isComposing || event.type === 'compositionstart') return;
    timer = setTimeout(async () => {
      const url = new URL(search.action || location.href);
      url.search = new URLSearchParams(new FormData(search));
      const controller = new AbortController();
      pending = controller;
      previous.setAttribute('aria-busy', 'true');
      try {
        const response = await fetch(url, {signal: controller.signal});
        const html = new DOMParser().parseFromString(await response.text(), 'text/html');
        const results = html.querySelector('[data-project-results]');
        if (controller.signal.aborted) return;
        if (!results || !response.ok) {
          location.assign(url);
          return;
        }
        previous.replaceWith(results);
        history.replaceState(null, '', url);
        // Revoking a grant should return to the currently displayed search.
        document.querySelectorAll('form.push input[name="q"]').forEach(field => { field.value = input.value; });
        document.querySelectorAll('form.push input[name="page"]').forEach(field => { field.value = '1'; });
      } catch {
        if (!controller.signal.aborted) location.assign(url);
      } finally {
        previous.removeAttribute('aria-busy');
      }
    }, 180);
  }
  input.addEventListener('input', scheduleSearch);
  input.addEventListener('compositionstart', scheduleSearch);
  input.addEventListener('compositionend', scheduleSearch);
  search.addEventListener('submit', () => {
    clearTimeout(timer);
    pending?.abort();
  });
}
