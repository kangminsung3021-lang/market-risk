/* 서비스워커 — 홈화면 앱으로 열리게 하고, 껍데기만 캐시한다.
 *
 * **여기서 가장 비싼 실수는 state.json 을 캐시하는 것이다.**
 *   이 프로젝트가 되풀이해 적은 말이 있다 — "어제 숫자를 오늘로 읽는
 *   사고가 가장 비싸다". 서비스워커는 그 사고를 아주 쉽게 만든다.
 *   폰 홈화면에서 열었는데 어제 배분이 떠 있으면, 사람은 그게 어제
 *   것인 줄 모른다. 화면이 "오늘 갱신 전" 경고를 내긴 하지만,
 *   **경고에 기대는 것보다 아예 캐시하지 않는 쪽이 낫다.**
 *
 *   그래서 .json 은 **네트워크만** 쓴다. 비행기 모드면 숫자가 안 뜨고
 *   "state.json 을 열어 주세요" 가 뜬다. 없는 것은 없다고 말한다 —
 *   이 프로젝트의 '없는 것과 0 은 다르다' 와 같은 규칙이다.
 *
 * 껍데기(화면·아이콘)는 캐시해 둔다. 그래야 아이콘을 누른 순간 바로
 * 뜨고, 그 다음에 숫자가 채워진다.
 */
const 판 = 'v29-52';
const 껍데기 = ['./', './index.html', './manifest.webmanifest',
                './icon-192.png', './icon-512.png', './icon-180.png'];

self.addEventListener('install', e => {
  e.waitUntil(caches.open(판).then(c => c.addAll(껍데기))
    .then(() => self.skipWaiting()).catch(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  //  옛 판 캐시를 지운다. 안 지우면 새 화면을 올려도 옛 화면이 뜬다.
  e.waitUntil(caches.keys()
    .then(ks => Promise.all(ks.filter(k => k !== 판).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  //  자료는 캐시하지 않는다. 캐시도 안 읽고, 캐시에 쓰지도 않는다.
  if (url.pathname.endsWith('.json') && !url.pathname.endsWith('.webmanifest')) {
    e.respondWith(fetch(req, { cache: 'no-store' }));
    return;
  }

  //  껍데기는 캐시 먼저, 뒤에서 조용히 새로 받아 둔다.
  e.respondWith(caches.match(req).then(hit => {
    const net = fetch(req).then(res => {
      if (res && res.ok) {
        const copy = res.clone();
        caches.open(판).then(c => c.put(req, copy));
      }
      return res;
    }).catch(() => hit);
    return hit || net;
  }));
});
